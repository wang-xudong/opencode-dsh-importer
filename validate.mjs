// DSH 导入日志五层校验:loadStored + adoptSessionEvent + foldSurface + inbox 回放 + 派生历史配对
// 用法:node validate.mjs <session.jsonl.zstd 路径> <session id> [sessions root]
//
// DSH 包定位:优先 DSH_PKG_ROOT 环境变量(指向 @deepseek-ai/dsh 包目录),
// 否则从 `dsh` 可执行文件真实路径推导。无需硬编码安装路径。
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { realpathSync } from 'node:fs'
import { join, dirname } from 'node:path'

function resolveDshPackages() {
  let pkgRoot = process.env.DSH_PKG_ROOT
  if (!pkgRoot) {
    let bin
    try {
      bin = execFileSync('which', ['dsh'], { encoding: 'utf8' }).trim().split('\n')[0]
    } catch {
      bin = ''
    }
    if (!bin) {
      throw new Error('无法定位 DSH 安装:请设置环境变量 DSH_PKG_ROOT 指向 @deepseek-ai/dsh 包目录')
    }
    // dsh bin(可能为符号链接)真实路径的包根:.../@deepseek-ai/dsh/lib/bin.js -> .../@deepseek-ai/dsh
    pkgRoot = dirname(dirname(realpathSync(bin)))
  }
  const require = createRequire(join(pkgRoot, 'resolve-helper.js'))
  const resolve = (name) => require.resolve(name)
  return {
    persistence: resolve('@deepseek-ai/dsh-session-persistence-jsonl'),
    session: resolve('@deepseek-ai/dsh-session'),
    cordis: resolve('@deepseek-ai/cordis'),
  }
}

const pkgs = resolveDshPackages()
const { JsonlSessionPersistence } = await import(pkgs.persistence)
const { adoptSessionEvent, foldSurface } = await import(pkgs.session)

const [logPath, sid, root] = process.argv.slice(2)

// ① 持久化读取
const m = await import(pkgs.cordis)
const ctx = new (m.Context ?? m.default)()
ctx.sessions = { list: () => [] }
const p = new JsonlSessionPersistence(ctx, { root: root ?? logPath.replace(/sessions\/.*/, 'sessions') })
const loaded = await p.loadStored(sid)
console.log(`① loadStored: ${loaded.events.length} 个事件 ✅`)

// ② 领域校验
for (const e of loaded.events) adoptSessionEvent(e)
console.log('② adoptSessionEvent: 全部通过 ✅')

// ③ surface 折叠
const fold = foldSurface(loaded.events)
console.log(`③ foldSurface: 通过 ✅ nodes=${fold.nodes.length}`)

// ④ 收件箱回放(Inbox.apply 的精确镜像)
const state = { 'next-turn': [], 'next-step': [] }
for (const e of loaded.events) {
  if (e.type !== 'agent/inbox/spliced') continue
  const s = e.data
  const inbox = state[s.target]
  const removedCount = s.removedCount ?? 0
  if (!Number.isSafeInteger(s.start) || s.start < 0 || s.start > inbox.length
    || !Number.isSafeInteger(removedCount) || removedCount < 0
    || s.start + removedCount > inbox.length) {
    throw new Error(`④ invalid inbox splice at seq ${e.seq}: ${JSON.stringify(s)}`)
  }
  const candidate = [...inbox.slice(0, s.start), ...s.inserted, ...inbox.slice(s.start + removedCount)]
  const ids = new Set()
  const all = s.target === 'next-turn' ? [...candidate, ...state['next-step']] : [...state['next-turn'], ...candidate]
  for (const msg of all) {
    if (ids.has(msg.id)) throw new Error(`④ duplicate pending id "${msg.id}" at seq ${e.seq}`)
    ids.add(msg.id)
  }
  state[s.target] = candidate
}
console.log(`④ inbox 回放: 通过 ✅ 最终队列 next-turn=${state['next-turn'].length} next-step=${state['next-step'].length}`)

// ⑤ 派生历史配对(模型请求组装要求:tool-result 前必须有带匹配 tool-call 的助手消息)
const pendingCalls = new Map() // callId -> seq
let derived = 0
for (const e of loaded.events) {
  if (e.type === 'assistant/message') {
    for (const block of e.data.message.content) {
      if (block?.type === 'tool-call') pendingCalls.set(block.id, e.seq)
    }
  } else if (e.type === 'tool/result') {
    const callId = e.data.message.source.callId
    if (!pendingCalls.has(callId)) {
      throw new Error(`⑤ seq ${e.seq}: tool-result "${callId}" 没有前置 tool-call(违反 API 配对要求)`)
    }
    pendingCalls.delete(callId)
    derived++
  }
}
if (pendingCalls.size > 0) {
  console.log(`⑤ 注意: ${pendingCalls.size} 个 tool-call 没有对应 result(未完成调用,不影响配对)`)
}
console.log(`⑤ 派生历史配对: 通过 ✅ ${derived} 个 tool-result 全部配对`)

ctx.dispose?.()
console.log('===== 五层校验全部通过 =====')
