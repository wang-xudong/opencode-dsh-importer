#!/usr/bin/env python3
"""opencode 会话导出 → DSH 会话日志 导入器(通用版)

用法:
  python3 opencode-to-dsh.py <export.json> <输出根目录> [选项]

选项:
  --mode full|tail   导入模式。默认:导出含 compaction 标记则 tail,否则 full
                     full = 导入全部历史;tail = 最后压缩点之后 + 压缩前摘要
  --sid session-xxx  固定会话 ID(默认随机生成)
  --cwd /path        覆盖工作目录(默认取导出里的 directory,再兜底当前目录)
  --title 标题       覆盖会话标题(tail 模式默认加 " (续聊版)" 后缀)
  --tz 时区          消息 source 里的时区(默认自动探测本机时区)
  --model 模型ID     覆盖模型标识(默认取导出里的 model.id)
  --provider 提供方  覆盖 provider 标识(默认 deepseek-official)
  --validate         转换后调用 validate.mjs 做五层校验(需同目录)
  --export-out 路径  保留过滤后的中间导出 JSON(默认不写)

tail 模式说明:
  opencode 长会话会被 compact 多次,模型实际上下文 = 摘要 + 尾部窗口。
  本模式自动找到最后一次压缩的 tail_start_id,只导入尾部消息,
  并从每次压缩点之前的助手总结消息中拼出摘要前缀,复刻当时的上下文结构。
"""
import json
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
VALIDATOR = os.path.join(HERE, 'validate.mjs')
SUMMARY_SOURCE_LOOKBACK = 10   # 压缩点前多少条消息内找总结
SUMMARY_SOURCE_CAP = 800       # 每条总结素材最大字符数


def parse_args(argv):
    args = {'mode': None, 'sid': None, 'cwd': None, 'title': None,
            'tz': None, 'model': None, 'provider': 'deepseek-official',
            'validate': False, 'export_out': None, 'pos': []}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == '--mode' and i + 1 < len(argv):
            args['mode'] = argv[i + 1]; i += 2
        elif a == '--sid' and i + 1 < len(argv):
            args['sid'] = argv[i + 1]; i += 2
        elif a == '--cwd' and i + 1 < len(argv):
            args['cwd'] = argv[i + 1]; i += 2
        elif a == '--title' and i + 1 < len(argv):
            args['title'] = argv[i + 1]; i += 2
        elif a == '--tz' and i + 1 < len(argv):
            args['tz'] = argv[i + 1]; i += 2
        elif a == '--model' and i + 1 < len(argv):
            args['model'] = argv[i + 1]; i += 2
        elif a == '--provider' and i + 1 < len(argv):
            args['provider'] = argv[i + 1]; i += 2
        elif a == '--export-out' and i + 1 < len(argv):
            args['export_out'] = argv[i + 1]; i += 2
        elif a == '--validate':
            args['validate'] = True; i += 1
        else:
            args['pos'].append(a); i += 1
    if len(args['pos']) < 2:
        raise SystemExit(__doc__)
    if args['mode'] not in (None, 'full', 'tail'):
        raise SystemExit(f'未知模式: {args["mode"]}(可选 full/tail)')
    args['export'], args['root'] = args['pos'][0], args['pos'][1]
    return args


def detect_timezone():
    """探测本机时区:优先 /etc/timezone(Linux),其次 date 命令,兜底 UTC。"""
    try:
        with open('/etc/timezone', encoding='utf-8') as f:
            tz = f.read().strip()
            if tz:
                return tz
    except OSError:
        pass
    try:
        out = subprocess.run(['date', '+%Z'], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return 'UTC'


def find_compactions(msgs):
    """返回 [(消息索引, tail_start_id)] —— 导出里所有 compaction 标记。"""
    found = []
    for i, m in enumerate(msgs):
        for p in m.get('parts', []):
            if p.get('type') == 'compaction':
                found.append((i, p.get('tail_start_id')))
    return found


def compose_summary(msgs, compactions):
    """从每个压缩点之前的助手总结消息中拼摘要。"""
    parts = []
    for n, (idx, _) in enumerate(compactions, start=1):
        for j in range(idx - 1, max(-1, idx - 1 - SUMMARY_SOURCE_LOOKBACK), -1):
            if j < 0:
                break
            m = msgs[j]
            if m['info'].get('role') != 'assistant':
                continue
            text = next((p.get('text', '') for p in m.get('parts', [])
                         if p.get('type') == 'text'), None)
            if text:
                parts.append(f'【第 {n} 次压缩前的总结】\n{text[:SUMMARY_SOURCE_CAP]}')
                break
    if not parts:
        return None
    header = '[本会话前半段已在 opencode 中压缩,以下为压缩前的关键总结,供延续上下文]\n\n'
    return header + '\n\n'.join(parts)


def build_messages(msgs, compactions, mode):
    """按模式过滤消息,返回 (消息列表, 标题后缀, 是否插入了摘要)。"""
    if mode == 'tail' and compactions:
        last_tail = compactions[-1][1]
        start = next(i for i, m in enumerate(msgs) if m['info'].get('id') == last_tail)
        summary = compose_summary(msgs, compactions)
        tail = msgs[start:]
        if summary:
            first_time = tail[0]['info'].get('time', {}).get('created')
            synth = {'info': {'role': 'user',
                              'time': {'created': first_time - 1000 if first_time else None}},
                     'parts': [{'type': 'text', 'text': summary}]}
            if synth['info']['time']['created'] is None:
                del synth['info']['time']
            return [synth] + tail, ' (续聊版)', True
        return tail, ' (续聊版)', False
    return msgs, '', False


def ev(events, type_, data, base):
    e = {'type': type_, 'seq': len(events), 'time': int(base + len(events)), 'data': data}
    events.append(e)
    return e


def convert(messages, title, cwd, model_id, session_id, base, provider='deepseek-official', tz='UTC'):
    events = []
    # 引导事件(镜像真实日志)
    ev(events, 'permission/preset', {'preset': 'workspace-write'}, base)
    ev(events, 'sandbox/mode', {'mode': 'workspace-write'}, base)
    ev(events, 'approval/policy', {'policy': 'ask'}, base)

    first_user_seq = None
    for turn, m in enumerate(messages, start=1):
        role, parts = m['info'].get('role'), m.get('parts', [])
        um = None
        if role == 'user':
            texts = []
            for p in parts:
                if p.get('type') == 'text':
                    texts.append(p.get('text', ''))
                elif p.get('type') == 'file':
                    texts.append(f"[附件: {p.get('filename', '')}]")
            text = '\n'.join(texts)
            um = {'content': [{'type': 'text', 'text': text}],
                  'source': {'kind': 'user', 'rpcId': str(uuid.uuid4()),
                             'clientTimeZone': tz},
                  'role': 'user', 'id': str(uuid.uuid4())}
            # 收件箱 append(先入队)
            ev(events, 'agent/inbox/spliced', {'target': 'next-turn', 'start': 0,
                                               'inserted': [um]}, base)
        ev(events, 'turn/start', {'turn': turn}, base)
        if um is not None:
            # 收件箱 claim(再取出)
            ev(events, 'agent/inbox/spliced', {'target': 'next-turn', 'start': 0,
                                               'removedCount': 1, 'inserted': []}, base)
        ev(events, 'step/start', {'turn': turn, 'step': 1}, base)
        if role == 'user':
            e = ev(events, 'user/message', um, base)
            e['surfaceOp'] = 'append'
            if first_user_seq is None:
                first_user_seq = e['seq']
                ev(events, 'session/title', {'title': title, 'messageSeqs': [first_user_seq],
                                             'source': {'kind': 'fallback'}}, base)
            if turn == 1:
                ev(events, 'request/header',
                   {'header': {'config': {'provider': provider, 'model': model_id,
                                          'reasoningEffort': 'max', 'maxTokens': 256000},
                               'adapterDefaults': {'maxTokens': True},
                               'system': f'Imported from opencode: {title}.'},
                    'reason': 'initial'}, base)
                ev(events, 'request/context', {'provider': provider,
                                               'model': model_id, 'contextWindow': 1000000}, base)
        else:
            reasoning = next((p.get('text') for p in parts if p.get('type') == 'reasoning'), None)
            text = next((p.get('text') for p in parts if p.get('type') == 'text'), None)
            tool_infos = []
            for p in parts:
                if p.get('type') != 'tool':
                    continue
                state = p.get('state') or {}
                call_id = p.get('callID') or ('call_' + uuid.uuid4().hex)
                name = p.get('tool') or 'unknown'
                inp = state.get('input', p.get('input'))
                args = json.dumps(inp, ensure_ascii=False, separators=(',', ':')) if inp is not None else '{}'
                tool_infos.append((p, state, call_id, name, args))
            if reasoning or text or tool_infos:
                content = []
                if reasoning:
                    content.append({'type': 'reasoning', 'text': reasoning})
                if text:
                    content.append({'type': 'text', 'text': text})
                for _, _, call_id, name, args in tool_infos:
                    content.append({'type': 'tool-call', 'id': call_id, 'name': name,
                                    'arguments': args})
                msg = {'role': 'assistant', 'content': content,
                       'source': {'kind': 'model', 'provider': provider,
                                  'model': model_id}, 'id': str(uuid.uuid4())}
                e = ev(events, 'assistant/message', {'turn': turn, 'step': 1, 'message': msg}, base)
                e['surfaceOp'] = 'append'
            for p, state, call_id, name, args in tool_infos:
                ev(events, 'tool/call', {'turn': turn, 'step': 1, 'callId': call_id,
                                         'name': name, 'arguments': args}, base)
                out = state.get('output', p.get('output'))
                if not isinstance(out, str):
                    out = json.dumps(out, ensure_ascii=False) if out is not None else ''
                tres = {'turn': turn, 'step': 1,
                        'message': {'id': str(uuid.uuid4()), 'role': 'user',
                                    'source': {'kind': 'tool', 'callId': call_id},
                                    'content': [{'type': 'tool-result', 'toolCallId': call_id,
                                                 'isError': False,
                                                 'content': [{'type': 'text', 'text': out}]}]}}
                if (state.get('status') or 'completed') not in ('completed', 'success'):
                    tres['error'] = {'name': 'Error', 'code': 'UNKNOWN'}
                e = ev(events, 'tool/result', tres, base)
                e['surfaceOp'] = 'append'
        ev(events, 'step/end', {'turn': turn, 'step': 1}, base)
        ev(events, 'turn/end', {'turn': turn, 'reason': {'kind': 'completed'}}, base)
    return events


def project_key(cwd):
    out, run = '', False
    for ch in cwd:
        if ch in '/\\:':
            if not run:
                out += '-'
            run = True
        elif ch != '~' and (ch.isalnum() and ord(ch) < 128 or ch in '._-'):
            out += ch
            run = False
        else:
            out += '~' + format(ord(ch), '04X')
            run = False
    return '--' + (out.lstrip('-') or 'root')[:251] + '--'


def write_log(root, cwd, session_id, header, events):
    d = os.path.join(root, 'sessions', project_key(cwd), session_id)
    os.makedirs(d, exist_ok=True)
    body = '\n'.join(json.dumps(e, ensure_ascii=False, separators=(',', ':')) for e in events)
    final = os.path.join(d, 'session.jsonl.zstd')

    def zframe(text):
        r = subprocess.run(['zstd', '-q', '-c'], input=(text + '\n').encode(),
                           capture_output=True)
        if r.returncode:
            raise SystemExit('zstd: ' + r.stderr.decode())
        return r.stdout

    with open(final, 'wb') as f:
        f.write(zframe(json.dumps(header, ensure_ascii=False)))
        f.write(zframe(body))
    return final


def main():
    args = parse_args(sys.argv[1:])
    d = json.load(open(args['export']))
    info, msgs = d['info'], d['messages']

    compactions = find_compactions(msgs)
    mode = args['mode'] or ('tail' if compactions else 'full')
    messages, title_suffix, inserted = build_messages(msgs, compactions, mode)
    if args['export_out']:
        out = dict(d)
        out['messages'] = messages
        out['info'] = dict(info, title=(args['title'] or info.get('title') or '') + title_suffix)
        json.dump(out, open(args['export_out'], 'w'), ensure_ascii=False)

    cwd = args['cwd'] or info.get('directory') or os.getcwd()
    session_id = args['sid'] or ('session-' + uuid.uuid4().hex)
    title = (args['title'] or info.get('title') or 'Imported from opencode') + title_suffix
    model_id = args['model'] or (info.get('model') or {}).get('id') or 'deepseek-v4-pro'
    tz = args['tz'] or detect_timezone()
    base = (messages[0]['info'].get('time', {}).get('created')
            if messages and messages[0]['info'].get('time') else int(time.time() * 1000))

    events = convert(messages, title, cwd, model_id, session_id, base,
                     provider=args['provider'], tz=tz)
    header = {'type': 'session', 'version': 0, 'id': session_id, 'createdAt': base,
              'cwd': cwd, 'delegationDepth': 0, 'agentPreset': 'standard'}
    final = write_log(args['root'], cwd, session_id, header, events)

    kinds = {}
    for e in events:
        kinds[e['type']] = kinds.get(e['type'], 0) + 1
    print(f'模式: {mode} | 压缩点: {len(compactions)} 个 | 摘要: {"已插入" if inserted else "无"}')
    print(f'生成: {final}')
    print(f'事件数: {len(events)} | 回合数: {len(messages)} | cwd: {cwd} | 标题: {title}')
    print(f'事件分布: {kinds}')

    if args['validate']:
        if not os.path.exists(VALIDATOR):
            raise SystemExit(f'找不到校验器: {VALIDATOR}(--validate 需与 validate.mjs 同目录)')
        r = subprocess.run(['node', VALIDATOR, final, session_id,
                            os.path.join(args['root'], 'sessions')],
                           capture_output=True, text=True)
        print(r.stdout, end='')
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            raise SystemExit(f'校验失败(exit {r.returncode})')


if __name__ == '__main__':
    main()
