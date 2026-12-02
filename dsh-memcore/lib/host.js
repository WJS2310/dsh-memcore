// dsh-memcore（记忆引擎）· 宿主半边
//
// 职责：把已经写好的 Python memcore 检索系统递到使用者手里。
//   工具：memcore_search(关键词) 出候选编号列表；memcore_get(编号) 取全文 + 邻居。
//   提醒：agent/pre-step 单钩子，消息命中触发词就在思考前递一句。
//   设置页：写入池路径 / 目标会话（勾选 + 手填）/ 提醒设置 / 运行日志。
//
// ⚠⚠ 四条 DSH 踩坑实测的结论，别再踩：
//   1) 工具注册用**裸对象** ctx.tools.register({...})，绝不 import
//      '@deepseek-ai/dsh-tools' —— 那个包在 profile 的 node_modules 里解析不到
//      （实测 ERR_MODULE_NOT_FOUND），会整个插件加载不了。
//   2) 同理不声明 export const Config（schemastery），那个包也不在。
//      配置走自己的 json（$DSH_HOME/dsh-memcore-config.json）+ 自己的设置页。
//   3) Python 调用走**文件交换**：stdio:'ignore' + Python 自己写结果文件 + Node 读。
//      实测「接管子进程 stdio 管道」会 spawn EPERM。
//   4) ctx.effect 包住注册，卸载时 Cordis 自动收走。
//
// ⚠ 工具名统一带 memcore_ 前缀，避免和别处已有的通用工具名撞车。

import { spawn } from 'node:child_process'
import { readFileSync, writeFileSync, mkdirSync, statSync, existsSync, unlinkSync, readdirSync } from 'node:fs'
import { homedir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { randomUUID } from 'node:crypto'

export const name = 'memcore'

/** 需要的宿主服务。缺一个就在加载时报错（早炸早发现）。
 *  sessionTitle 不在这里 —— 它是可选服务，运行时 ctx.get 拿到就用、拿不到走投影缓存。
 *  timer 不在这里 —— 提醒走 agent/pre-step 事件钩子，不需要定时器服务。
 *  agent/pre-step 是 Cordis 事件，直接 ctx.on 挂即可，不用额外声明 inject。
 *  少挂一个服务 = 少一个「加载时 PENDING」的风险。 */
export const inject = ['tools', 'agents', 'sessions', 'webServer']

// ---------- 路径（全部跟随本包，搬到哪都能跑） ----------

const HERE = dirname(fileURLToPath(import.meta.url))   // dsh-memcore/lib
const 包根 = dirname(HERE)                              // dsh-memcore
const 程序目录 = join(包根, '程序')
const bridge路径 = join(程序目录, 'bridge.py')
const 运行目录 = join(包根, '.runtime')
const 库路径 = join(程序目录, 'data', 'memcore.db')

const DSH_HOME = process.env.DSH_HOME || join(homedir(), '.dsh')
const 配置文件 = join(DSH_HOME, 'dsh-memcore-config.json')
const 路由前缀 = '/dsh-memcore'

/** 默认写入池 = 包内「写入池」，可在设置页改到任意位置。 */
const 默认池 = join(包根, '写入池')

/** 默认 Python = DSH 自带的 3.12.14（不是 WindowsApps stub）。设置页可改。 */
const 默认python = join(DSH_HOME, 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')

const 源标记 = 'memcore'      // 提醒消息写进会话日志时的 source.kind，不能叫 'user'
const 日志上限 = 30

/** 提醒方式 / 触发时机是**固定**的（用户定的：这是唯一路径，不给下拉）。
 *  日后真要换，只改下面那几个小函数，配置结构、设置页、检索代码都不用动。 */
const 固定方式 = 'pre-step'
const 固定时机 = 'on-keyword'

/** ★ 防呆双壳：前后两段都由代码固定拼，用户改不了，也不在设置页展示。
 *  中间那段完全由使用者自己写（默认空、不预填充）。
 *  完整送出 = 提醒前缀 + 用户自己写的话 + 提醒后缀：
 *    <注意：这是记忆引擎的提醒，不是他发来的消息> …用户的话… <要不要查、以及怎么回答，都由你决定，要查就使用 memcore_search>
 *  这样即使中间空着或瞎写，模型也能认出这是提醒、知道该用哪个工具。 */
const 提醒前缀 = '<注意：这是记忆引擎的提醒，不是他发来的消息>'
const 提醒后缀 = '<要不要查、以及怎么回答，都由你决定，要查就使用 memcore_search>'

// ════════════════════════════════════════════════════════════════════════════
// ★ 提醒 —— agent/pre-step 单钩子（2026-11-29 定稿）
//
//   为什么是「单」钩子：这一轮的用户原话就在 payload.messages 里，「读」和
//   「递」能在同一个函数里做完，不用再挂 session/event、不用定时器、不用 followup。
//   session/event 是 append 提交之后的只读通知，赶到时本轮输入已冻结，改不动。
//
//   五个可替换的小函数（日后想换提醒方式 / 触发时机，只动这几处）：
//     命中触发词()  判「要不要提醒」      · 该提醒吗()   白名单硬闸门
//     节流放行()    十分钟只戳一次        · 拟提醒文案() 文案来自设置页
//     追加提醒()    ★ 唯一动手的一步：把一句话拼进本轮 messages 末尾
// ════════════════════════════════════════════════════════════════════════════

/** 会话 id 两种写法（xxx / session-xxx）算同一个。 */
function 会话键(v) {
  const s = String(v == null ? '' : v).trim()
  return s.startsWith('session-') ? s.slice('session-'.length) : s
}

/** ① 白名单硬闸门：只有被勾选 / 手填了 ID 的会话才会被提醒。唯一真相源。 */
function 该提醒吗(会话id, 配置) {
  if (!配置.开关) return false
  const 名单 = Array.isArray(配置.目标会话) ? 配置.目标会话.map(会话键) : []
  return 名单.includes(会话键(会话id))
}

/** ② 判定「这是不是真人（使用者）发的消息」。
 *  口径以 source.kind === 'user' 为准，另做三处兼容（DSH 实测过的排除法）：
 *    · 没带 source / kind 为空 → 老格式也当真人，避免「装上后永不触发」；
 *    · kind === 源标记（memcore）→ 自己上一轮注入的提醒，必须排除，否则套娃；
 *    · 带 form 的（time-context 等上下文注入）或其它插件来源 → 一律不算真人。
 *  只放行真人原话，正是用户要的「程序一个词都不替使用者猜」。 */
function 是真人消息(m) {
  if (!m || m.role !== 'user') return false
  const 源 = m.source
  if (!源) return true                       // 老格式没 source，当真人
  if (源.kind === 源标记) return false       // 自己注入的，排除
  if (源.form) return false                  // 别的插件的上下文注入，排除
  if (源.kind === 'user' || 源.kind === '' || 源.kind == null) return true
  return false                               // 其余 plugin:xxx 来源不算真人
}
function 真人正文(messages) {
  const 段 = []
  for (const m of Array.isArray(messages) ? messages : []) {
    if (!是真人消息(m)) continue
    for (const 块 of Array.isArray(m.content) ? m.content : []) {
      if (块 && 块.type === 'text' && typeof 块.text === 'string') 段.push(块.text)
    }
  }
  return 段.join('\n')
}

/** ③ 触发词：任一命中即触发（OR、子串包含、中文不分词）。词表留空 = 永不提醒。
 *  这是**人维护的信号表**，程序一个词都不替使用者猜。 */
function 命中触发词(正文, 配置) {
  const 词们 = Array.isArray(配置.触发词) ? 配置.触发词 : []
  if (词们.length === 0) return ''
  for (const 词 of 词们) {
    const s = String(词 == null ? '' : 词).trim()
    if (s && 正文.includes(s)) return s
  }
  return ''
}

/** ④ 节流：同会话从「上一次真正提醒」起算 N 分钟内不再戳。
 *  内存态，DSH 重启清零；没命中的消息不计时。0 分钟 = 每次命中都戳。 */
const 上次提醒 = new Map()
function 节流放行(会话id, 配置) {
  const 上次 = 上次提醒.get(会话键(会话id)) || 0
  return Date.now() - 上次 >= 配置.节流分钟 * 60 * 1000
}
function 记一次提醒(会话id) {
  上次提醒.set(会话键(会话id), Date.now())
}

/** ⑤ 文案：配置里只存「用户自己写的中间段」，前后两个防呆壳由代码强制拼。
 *  中间段默认空、不预填充 —— 用户怎么写都不影响壳子识别这是提醒、知道用哪个工具。 */
function 拟提醒文案(配置) {
  const 中段 = typeof 配置.提醒文案 === 'string' ? 配置.提醒文案.trim() : ''
  return 提醒前缀 + (中段 ? 中段 : '') + 提醒后缀
}

/** ★ 追加提醒 —— 唯一真正「动手」的一步。
 *  原样保留这一轮所有原话，只在末尾拼一条独立的 user 消息
 *  （带 id、source.kind='memcore'），交回 DSH 冻结成请求。
 *  这条会成为模型开口前看到的最后一句。不替代任何原话、不注入记忆正文。
 *  ⚠ 不 import createUserMessage：@deepseek-ai/dsh-llm 在 profile 的
 *    node_modules 里解析不到；这里按 DSH 实测形状手搓一份。 */
function 追加提醒(decision, 文案) {
  const 消息 = {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text: String(文案) }],
    source: { kind: 源标记 },
  }
  return { ...decision, messages: [...(decision.messages || []), 消息] }
}

/** 从 pre-step 的 payload 里挖会话 id。不同版本 agent 形状可能不同，多试几个。 */
function 取会话id(payload) {
  try {
    const a = payload && payload.agent
    const s = a && a.session
    return String(
      (s && (s.id || s.sessionId)) ||
      (a && (a.id || a.sessionId)) ||
      (payload && payload.session && payload.session.id) || ''
    )
  } catch (e) { return '' }
}

/** 唯一的钩子：挂在 agent/pre-step 上。{ prepend: true } 让自己成为最外层，
 *  追加的提醒才稳稳落在 decision.messages 末尾（官方 time-context 同款）。
 *  ⚠ waterfall 纪律：必须 await next()，否则等于否决整轮，模型不会开口。
 *  ⚠ 每轮现读配置，设置页改了立刻生效，不用重挂钩子。
 *  ⚠ 钩子内部任何异常都原样放行，绝不因为「提醒」搅黄一轮对话。
 *  ⚠ ctx.on 返回的「摘」函数由收摊调用，插件卸载时干净摘掉。 */
function 注册触发器(ctx, 记账) {
  const 摘 = ctx.on('agent/pre-step', async (payload, next) => {
    // 先留一份本轮原话与会话 id（waterfall 下游动的是 decision，payload 最干净）
    let 正文 = '', 会话id = ''
    try {
      正文 = 真人正文(payload && payload.messages)
      会话id = 取会话id(payload)
    } catch (e) {}

    const decision = await next()      // ★ 必须 await，不调用就是否决整轮
    try {
      if (!decision || decision.kind === 'reject') return decision
      const 信号 = payload && payload.signal
      if (信号 && 信号.aborted) return decision

      const 现 = 读配置()
      if (!现.开关) return decision
      if (!该提醒吗(会话id, 现)) return decision
      const 命中 = 命中触发词(正文, 现)
      if (!命中) return decision
      if (!节流放行(会话id, 现)) return decision

      记一次提醒(会话id)
      记账(`提醒：会话 ${短id(会话id)} 命中「${命中}」，已在思考前递一句`)
      return 追加提醒(decision, 拟提醒文案(现))
    } catch (e) {
      记账(`提醒钩子出错，本轮原样放行：${String((e && e.message) || e)}`)
      return decision
    }
  }, { prepend: true })
  return () => { try { if (typeof 摘 === 'function') 摘() } catch (e) {} }
}

// ════════════════════════════════════════════════════════════════════════════

// ---------- 配置读写 ----------

const 默认配置 = {
  开关: true,
  pythonPath: 默认python,
  写入池路径: 默认池,
  超时秒: 30,
  入库超时秒: 180,
  目标会话: [],                  // 勾选 + 手填合并到这一个数组
  触发词: [],                    // 留空 = 永不提醒；设置页随时增减
  节流分钟: 10,                  // 同会话 N 分钟内只戳一次；0 = 每次命中都戳
  提醒文案: '',                  // 默认空、不预填充；由使用者自己在设置页写
}

function 布(值, 兜) {
  if (typeof 值 === 'boolean') return 值
  if (值 === 'true' || 值 === 1 || 值 === '1') return true
  if (值 === 'false' || 值 === 0 || 值 === '0') return false
  return 兜
}
function 数(值, 兜, 小, 大) {
  const n = Number(值)
  if (!Number.isFinite(n)) return 兜
  return Math.min(大, Math.max(小, n))
}
function 会话id列表(值) {
  if (!Array.isArray(值)) return []
  const 出 = [], 见过 = new Set()
  for (const x of 值) {
    const s = String(x == null ? '' : x).trim()
    if (s === '') continue
    const 键 = 会话键(s)
    if (见过.has(键)) continue
    见过.add(键); 出.push(s)
  }
  return 出
}
/** 触发词：去空、去重、限长，不做任何语义加工（人要什么词就存什么词）。 */
function 触发词列表(值) {
  if (!Array.isArray(值)) return []
  const 出 = [], 见过 = new Set()
  for (const x of 值) {
    const s = String(x == null ? '' : x).trim().slice(0, 60)
    if (s === '' || 见过.has(s)) continue
    见过.add(s); 出.push(s)
  }
  return 出
}
/** 洗成一份一定能用的配置，永不抛错。 */
function 归一化(原始) {
  const 是对象 = 原始 && typeof 原始 === 'object' && !Array.isArray(原始)
  const 混 = 是对象 ? { ...默认配置, ...原始 } : { ...默认配置 }
  const 文案 = typeof 混.提醒文案 === 'string' ? 混.提醒文案.trim() : ''   // 允许空，不兜底
  return {
    开关: 布(混.开关, 默认配置.开关),
    pythonPath: typeof 混.pythonPath === 'string' && 混.pythonPath.trim()
      ? 混.pythonPath.trim() : 默认python,
    写入池路径: typeof 混.写入池路径 === 'string' && 混.写入池路径.trim()
      ? 混.写入池路径.trim() : 默认池,
    超时秒: Math.round(数(混.超时秒, 默认配置.超时秒, 5, 120)),
    入库超时秒: Math.round(数(混.入库超时秒, 默认配置.入库超时秒, 30, 900)),
    目标会话: 会话id列表(混.目标会话),
    触发词: 触发词列表(混.触发词),
    节流分钟: Math.round(数(混.节流分钟, 默认配置.节流分钟, 0, 1440)),
    提醒文案: 文案,
  }
}
function 读配置() {
  try {
    return 归一化(JSON.parse(readFileSync(配置文件, 'utf8').replace(/^\uFEFF/, '')))
  } catch (error) {
    return 归一化(null)
  }
}
function 写配置(配置) {
  try {
    mkdirSync(DSH_HOME, { recursive: true })
    writeFileSync(配置文件, JSON.stringify(配置, null, 2), 'utf8')
    return true
  } catch (error) { return false }
}

// ---------- 小工具 ----------

function 短id(id) {
  const s = String(id == null ? '' : id)
  return s.length <= 8 ? s : s.slice(-8)
}
function 现在显示() {
  const d = new Date(), 补 = (n) => String(n).padStart(2, '0')
  return `${补(d.getMonth() + 1)}-${补(d.getDate())} ${补(d.getHours())}:${补(d.getMinutes())}`
}
function 造结果文件() {
  mkdirSync(运行目录, { recursive: true })
  return join(运行目录, `res-${randomUUID()}.json`)
}

/**
 * 跑一次 Python bridge，结果走文件交换。
 * ⚠ stdio:'ignore' 是实测过的稳妥退路：不接管子进程管道就不会 EPERM。
 */
function 跑python(参数, 配置, 超时秒) {
  return new Promise((resolve) => {
    const 结果文件 = 造结果文件()
    let 完了 = false
    let 表 = null   // 必须先声明：spawn 同步抛错时 结束() 会用到它
    const 结束 = (对象) => {
      if (完了) return
      完了 = true
      if (表 !== null) clearTimeout(表)
      try { unlinkSync(结果文件) } catch (e) {}
      resolve(对象)
    }
    let 子
    try {
      子 = spawn(配置.pythonPath, [bridge路径, ...参数, '--out', 结果文件], {
        cwd: 程序目录,
        stdio: 'ignore',       // ★ 不接管 stdio
        windowsHide: true,
      })
    } catch (e) {
      return 结束({ ok: false, error: `起不了 Python：${String((e && e.message) || e)}` })
    }
    表 = setTimeout(() => {
      try { 子.kill() } catch (e) {}
      结束({ ok: false, error: `Python 超时（${超时秒} 秒）` })
    }, 超时秒 * 1000)
    子.on('error', (e) => 结束({ ok: false, error: `Python 起不来：${String((e && e.message) || e)}｜检查设置页的 Python 路径` }))
    子.on('close', (码) => {
      try {
        const 文本 = readFileSync(结果文件, 'utf8')
        if (!文本.trim()) return 结束({ ok: false, error: `Python 退出码 ${码}，没写结果文件` })
        return 结束(JSON.parse(文本))
      } catch (e) {
        return 结束({ ok: false, error: `Python 退出码 ${码}，结果读不到：${String((e && e.message) || e)}` })
      }
    })
  })
}

// ---------- 会话清单（设置页勾选用） ----------

const 标题缓存 = new Map()
const 标题缓存毫秒 = 30 * 1000
const 投影缓存目录 = join(DSH_HOME, 'storages', 'session_projcache', 'sessions')

function 取字符串(v) { return typeof v === 'string' && v.trim() !== '' ? v.trim() : undefined }
function 标题归一(t) {
  const 一行 = String(t).replace(/\s+/g, ' ').trim()
  return 一行.length <= 24 ? 一行 : 一行.slice(0, 23) + '…'
}
function 候选文件名(id) {
  const 名们 = [String(id)]
  if (String(id).startsWith('session-')) 名们.push(String(id).slice(8))
  else 名们.push('session-' + String(id))
  return [...new Set(名们)]
}
function 读投影缓存标题(id) {
  for (const 名 of 候选文件名(id)) {
    try {
      const 路 = join(投影缓存目录, 名 + '.json')
      const 信息 = statSync(路)
      if (!信息.isFile() || 信息.size > 8 * 1024 * 1024) continue
      const 格 = JSON.parse(readFileSync(路, 'utf8'))
      const rows = 格 && 格.record && 格.record.rows
      if (!rows) continue
      const 题 = 取字符串(rows.title && rows.title.val)
      if (题) return 标题归一(题)
      const 首 = rows.titleInput && rows.titleInput.val
      const 第一个 = 首 && (首.first !== undefined ? 首.first : Array.isArray(首) ? 首[0] : undefined)
      const 文字 = typeof 第一个 === 'string' ? 取字符串(第一个) : 取字符串(第一个 && 第一个.text)
      if (文字) return 标题归一(文字)
    } catch (e) {}
  }
  return ''
}
function 取标题(ctx, id, 会话) {
  try {
    const 服务 = ctx.get('sessionTitle')
    if (服务 && typeof 服务.get === 'function') {
      let 目标 = 会话
      if (!目标) {
        try { 目标 = typeof ctx.sessions.get === 'function' ? ctx.sessions.get(String(id)) : undefined }
        catch (e) { 目标 = undefined }
      }
      if (目标) {
        const 题 = 取字符串((服务.get(目标) || {}).title)
        if (题) return 标题归一(题)
      }
    }
  } catch (e) {}
  const 键 = String(id), 记 = 标题缓存.get(键)
  if (记 !== undefined && 记.到 > Date.now()) return 记.标题
  const 题 = 读投影缓存标题(键)
  标题缓存.set(键, { 标题: 题, 到: Date.now() + 标题缓存毫秒 })
  return 题
}
function 找agent(ctx, id) {
  const 原 = String(id == null ? '' : id).trim()
  if (原 === '') return undefined
  const 候选 = [原, 原.startsWith('session-') ? 原.slice(8) : 'session-' + 原]
  for (const 一个 of 候选) {
    try { const a = ctx.agents.get(一个); if (a !== undefined) return a } catch (e) {}
  }
  return undefined
}
/** 已归档会话 id 集合。DSH 的 sessions.list() 不过滤归档（官方设计：归档事实在
 *  workspace 域），所以清单必须自己读 archivedSessionIds 排除掉。
 *  ⚠ workspaceRegistry 是可选服务：拿不到就返回空集合，绝不因此拖垮插件加载。 */
function 归档集合(ctx) {
  try {
    const 注册 = ctx.get('workspaceRegistry')
    let 数组 = 注册 && 注册.archivedSessionIds
    if (typeof 数组 === 'function') 数组 = 数组.call(注册)   // 有些版本是 getter 方法
    const 源 = Array.isArray(数组) ? 数组
      : (数组 instanceof Set ? [...数组] : null)
    if (!源) return new Set()
    const 出 = new Set()
    for (const x of 源) {
      const s = String(x == null ? '' : x).trim()
      if (s !== '') { 出.add(会话键(s)); 出.add('session-' + 会话键(s)) }
    }
    return 出
  } catch (e) { return new Set() }
}

function 会话清单(ctx) {
  const 出 = [], 见过 = new Set()
  const 归档 = 归档集合(ctx)
  const 收 = (id, 会话) => {
    const s = String(id == null ? '' : id).trim()
    if (s === '' || 见过.has(会话键(s))) return
    // 归档的会话在 DSH 侧仍会被 sessions.list() 列出来（官方设计如此），这里滤掉。
    if (归档.has(会话键(s)) || 归档.has('session-' + 会话键(s))) return
    const 题 = 取标题(ctx, s, 会话)
    // 没起名字的会话（比如已删窗口的子 agent 残留）一律不列出来：
    // 这些既是残留、又没法在界面上区分，列出来只会造成困惑。
    if (题 === '') return
    见过.add(会话键(s))
    const a = 找agent(ctx, s)
    出.push({
      id: s,
      标题: 题,
      活着: a !== undefined,
      状态: a && a.status !== undefined ? String(a.status) : a ? '?' : '没活着',
      已勾: (() => {
        const 名单 = 读配置().目标会话.map(会话键)
        return 名单.includes(会话键(s))
      })(),
    })
  }
  try {
    const 服务 = ctx.get('sessions')
    const 活们 = 服务 && typeof 服务.list === 'function' ? 服务.list() || [] : []
    for (const s of 活们) 收(s && (s.id || s.sessionId), s)
  } catch (e) {}
  try {
    for (const a of ctx.agents.list()) 收(a && (a.id || (a.session && a.session.id)))
  } catch (e) {}
  return 出.sort((x, y) => {
    if (x.标题 !== y.标题) {
      if (x.标题 === '') return 1
      if (y.标题 === '') return -1
      return x.标题.localeCompare(y.标题, 'zh')
    }
    return x.id.localeCompare(y.id)
  })
}

// ---------- 工具（裸注册，不 import dsh-tools） ----------

export function apply(ctx) {
  const 日志 = []
  /** 编号 → cid，单槽。新 search 覆盖旧的；重启失效。 */
  let lastMap = {}
  let 触发器收摊 = null

  function 记账(文本) {
    const 条 = { 时间: 现在显示(), 文本: String(文本) }
    日志.push(条)
    if (日志.length > 日志上限) 日志.shift()
    try { ctx.logger.info(`memcore: ${条.文本}`) } catch (e) {}
    return 条
  }

  // ---- 检索工具 ----
  const 搜索工具 = {
    name: 'memcore_search',
    description: [
      '检索记忆库。当你觉得对方在问过去的事、某件具体的事、或需要回忆细节时用。',
      '填 2-6 个关键词（不要贴整句：口语整句会稀释命中，关键词才准）。',
      '返回编号候选列表，需要看全文再用 memcore_get 按编号取。',
    ].join(' '),
    parameters: {
      type: 'object',
      properties: {
        keywords: {
          type: 'string',
          description: '2-6 个检索关键词，空格分隔，例如「会议 结论」或「旅行 安排」。',
        },
      },
      required: ['keywords'],
      additionalProperties: false,
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: String(value == null ? '' : value) }],
    },
    async execute(args) {
      const 词 = String((args && args.keywords) || '').trim()
      if (!词) return '关键词没填：给 2-6 个空格分隔的词。'
      let r
      try { r = await 跑python(['search', 词], 读配置(), 读配置().超时秒) }
      catch (e) { return `记忆检索失败：${String((e && e.message) || e)}` }
      if (!r || !r.ok) return `记忆检索失败：${(r && (r.error || r.说)) || '没有结果'}`
      lastMap = r.map || {}
      记账(`检索「${词}」→ ${r.count} 条（确认 ${r.confirmed}）`)
      return r.display
    },
    presentCall(args) {
      return { card: 'generic', title: '检索记忆引擎', kind: 'read',
        rawInput: args && args.keywords ? String(args.keywords) : undefined }
    },
  }

  const 取回工具 = {
    name: 'memcore_get',
    description: [
      '按 memcore_search 返回的编号取回那条记忆的完整正文；',
      '对话原文会附带前后各一条同场对话。只在需要看全文时用——',
      '光判断相关性的话候选列表够了。',
    ].join(' '),
    parameters: {
      type: 'object',
      properties: {
        index: { type: 'integer', description: '候选编号，例如 1、2、3。必须是最近一次 memcore_search 返回的编号。' },
      },
      required: ['index'],
      additionalProperties: false,
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: String(value == null ? '' : value) }],
    },
    async execute(args) {
      const 号 = String((args && args.index) ?? '').trim()
      if (!号) return '编号没填：给 memcore_search 返回的编号。'
      const cid = lastMap[号]
      if (!cid) return '编号已失效，请先调用 memcore_search 重新检索。'
      let r
      try { r = await 跑python(['get', cid, 号], 读配置(), 读配置().超时秒) }
      catch (e) { return `取回失败：${String((e && e.message) || e)}` }
      if (!r || !r.ok) return `取回失败：${(r && (r.error || r.说)) || '没有结果'}`
      记账(`取回第 ${号} 条全文`)
      return r.display
    },
    presentCall(args) {
      return { card: 'generic', title: '取回记忆全文', kind: 'read',
        rawInput: args && args.index != null ? String(args.index) : undefined }
    },
  }

  if (!ctx.tools || typeof ctx.tools.register !== 'function') {
    try { ctx.logger.warn('memcore: 没有 tools 服务，两个工具没注册上') } catch (e) {}
  } else {
    ctx.effect(() => ctx.tools.register(搜索工具), 'memcore: memcore_search 工具')
    ctx.effect(() => ctx.tools.register(取回工具), 'memcore: memcore_get 工具')
  }

  // ---------- HTTP（设置页用） ----------

  const 读体 = async (req) => {
    let body = ''
    for await (const chunk of req) body += chunk
    try { return JSON.parse(body || '{}') } catch (e) { return {} }
  }
  const 回 = (res, o) => {
    res.writeHead(200, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' })
    res.end(JSON.stringify(o))
  }
  const 路线 = (路径, handler) =>
    ctx.effect(() => ctx.webServer.register({
      kind: 'exact', path: 路径,
      handler: async (req, res) => {
        try { await handler(req, res) }
        catch (e) { 回(res, { ok: false, 说: String((e && e.message) || e) }) }
      },
    }), `memcore: ${路径}`)

  /** 设置页要显示的一切。 */
  const 概况 = () => {
    const 配置 = 读配置()
    const 池 = 配置.写入池路径
    let 纪要数 = 0, 会话数 = 0
    try {
      纪要数 = readdirSync(join(池, '纪要池提取')).filter((f) => f.endsWith('.md')).length
      会话数 = readdirSync(join(池, '原文池提取')).filter((f) => f.endsWith('.zstd')).length
    } catch (e) {}
    // 库条数：读 Python 入库时写的小缓存（不在这里起 Python、不碰 node:sqlite）
    let 库条数 = null
    try {
      const 缓存 = JSON.parse(readFileSync(join(程序目录, 'data', 'memcore_count.json'), 'utf8'))
      // 缓存是入库时写的；若库路径跟当前不一致（换了机器/挪了包），宁可显示未知
      const 同库 = !缓存.库 || String(缓存.库).replace(/\\/g, '/') === 库路径.replace(/\\/g, '/')
      if (缓存 && typeof 缓存.条数 === 'number' && 同库) 库条数 = 缓存.条数
    } catch (e) {}
    return {
      ok: true,
      配置,
      配置文件,
      包根,
      库路径,
      库条数,
      库在: existsSync(库路径),
      python在: existsSync(配置.pythonPath),
      池在: existsSync(池),
      纪要数, 会话数,
      会话清单: 会话清单(ctx),
      日志,
      提醒: {
        方式: 固定方式, 时机: 固定时机,
        触发词数: 配置.触发词.length,
        节流分钟: 配置.节流分钟,
      },
    }
  }

  路线(`${路由前缀}/state`, async (req, res) => { await 读体(req); 回(res, 概况()) })

  /** 保存：合并语义（只覆盖传上来的字段），勾选一改就自动发补丁过来。 */
  路线(`${路由前缀}/save`, async (req, res) => {
    const 来 = await 读体(req)
    const 新 = 归一化({ ...读配置(), ...(来 && typeof 来 === 'object' ? 来 : {}) })
    if (!写配置(新)) return 回(res, { ok: false, 说: `写不进配置文件：${配置文件}` })
    记账(`设置已保存（写入池 ${新.写入池路径}｜白名单 ${新.目标会话.length} 个会话｜触发词 ${新.触发词.length} 个｜节流 ${新.节流分钟} 分钟）`)
    // 提醒钩子每轮现读配置，改完立刻生效，不用重挂。
    // 触发词 / 节流 / 文案 全部即时反映到下一轮 pre-step。
    回(res, { ...概况(), 说: '保存好了' })
  })

  /** 入库：mode=append 增量追加（默认）/ rebuild 全量重建（清库重灌）。
   *  两种模式的日志和结果都写进运行日志，设置页直接看得到。 */
  路线(`${路由前缀}/ingest`, async (req, res) => {
    const 来 = await 读体(req)
    const 配置 = 读配置()
    const 模式 = 来 && 来.mode === 'rebuild' ? 'rebuild' : 'append'
    const 名 = 模式 === 'rebuild' ? '重建入库' : '增量入库'
    记账(`开始${名}：写入池 ${配置.写入池路径}`)
    const r = await 跑python(['ingest', 配置.写入池路径, 模式], 配置, 配置.入库超时秒)
    if (!r || !r.ok) {
      const 原因 = (r && (r.说 || r.error)) || '没拿到结果'
     记账(`${名}失败：${原因}`)
      return 回(res, { ...概况(), ok: false, 说: 原因 })
    }
    // 增量：告诉用户「原 X → 现 Y，新增 Z」——他要知道这次到底加进去没有、加了多少。
    // 重建：只报「现库 X 条」——原来的条数已经被清空，说它没意义。
    if (模式 === 'rebuild') {
      记账(`重建记忆库成功：现库 ${r.现条数 != null ? r.现条数 : r.总数} 条`)
    } else {
      const 增 = r.新增数 != null ? r.新增数 : '?'
      记账(`增量入库成功：原库 ${r.原条数 != null ? r.原条数 : '?'} 条 → 现库 `
        + `${r.现条数 != null ? r.现条数 : r.总数} 条，本次新增 ${增} 条`)
    }
    if (r.日志) {
      // 挑一句总结行（巩固统计 / 完成行）记进运行日志，比无脑取末行更有信息量。
      const 行们 = String(r.日志).split('\n').map((s) => s.trim()).filter(Boolean)
      const 总结 = 行们.find((s) => s.includes('═══ 巩固'))
        || 行们.find((s) => s.startsWith('完成。'))
        || 行们.slice(-1)[0] || ''
      记账(`${名}日志尾：${总结.replace(/^═══\s*/, '')}`)
    }
    回(res, { ...概况(), ok: true, 说: r.说, 总数: r.总数, 入库日志: r.日志 })
  })

  /** 宿主侧自检项：真相在 host 里的那几项（Python 看不到）。
   *  · 配置文件可读写 —— 所有设置保存都走它
   *  · 提醒三闸门 —— 开关 / 白名单 / 触发词，任一空或关则提醒永不触发 */
  function 宿主自检项(配置) {
    const 出 = []
    // 配置文件：目录能建、文件能写（用临时文件试写，写完即删，不碰真配置）
    try {
      mkdirSync(DSH_HOME, { recursive: true })
      const 试 = join(DSH_HOME, `.memcore-write-test-${randomUUID()}`)
      writeFileSync(试, 'ok', 'utf8')
      unlinkSync(试)
      出.push({ 项: '配置文件可写', ok: true, 说明: `设置能存到 ${配置文件}` })
    } catch (e) {
      出.push({ 项: '配置文件可写', ok: false,
        说明: `写不进 ${DSH_HOME}：${String((e && e.message) || e)} —— 设置改了会丢` })
    }
    // 提醒三闸门
    出.push({ 项: '提醒开关', ok: !!配置.开关,
      说明: 配置.开关 ? '已开' : '已关 —— 提醒不会触发（检索工具仍可用）' })
    出.push({ 项: '白名单会话', ok: 配置.目标会话.length > 0,
      说明: 配置.目标会话.length > 0
        ? `已勾 ${配置.目标会话.length} 个会话`
        : '一个都没勾 —— 提醒不会触发，去设置页勾一个会话' })
    出.push({ 项: '触发词', ok: 配置.触发词.length > 0,
      说明: 配置.触发词.length > 0
        ? `${配置.触发词.length} 个词`
        : '空的 —— 提醒不会触发，去设置页加第一个词' })
    return 出
  }

  /** 合并自检：Python 侧体检 + 宿主侧体检，逐项写进运行日志。 */
  function 合并自检(r, 配置) {
    const 项 = [...(r.项 || []), ...宿主自检项(配置)]
    const 坏 = 项.filter((x) => !x.ok && !/提醒开关|白名单会话|触发词/.test(x.项))
    记账(`插件自检：${项.length} 项检查，${坏.length} 项异常`)
    for (const x of 项) 记账(`  ${x.ok ? '✓' : '✗'} ${x.项}：${x.说明}`)
    return { ok: true, 项,
      说: `自检完成：${项.length} 项检查${坏.length ? `，${坏.length} 项异常` : '，无异常'}` }
  }

  /** 插件自检：Python / 内核 / 库 / 表结构 / 依赖 / 写入池 / 格式 / WAL / 检索 + 宿主闸门。 */
  路线(`${路由前缀}/selftest`, async (req, res) => {
    await 读体(req)
    const 配置 = 读配置()
    记账('开始插件自检…')
    const r = await 跑python(['selftest', 配置.写入池路径], 配置, 配置.超时秒)
    if (!r || !r.ok) {
      const 原因 = (r && (r.error || r.说)) || '没拿到结果'
      记账(`插件自检失败：${原因}`)
      return 回(res, { ok: false, 说: 原因 })
    }
    回(res, 合并自检(r, 配置))
  })

  // ---------- 启动 ----------
  ctx.effect(() => {
    const 配置 = 读配置()
    记账(`记忆引擎已加载｜库 ${库路径}｜写入池 ${配置.写入池路径}｜白名单 ${配置.目标会话.length} 个会话`)
    记账(`提醒钩子已挂：${固定方式} / ${固定时机}｜触发词 ${配置.触发词.length} 个｜节流 ${配置.节流分钟} 分钟`)
    if (配置.触发词.length === 0) 记账(`触发词是空的：现在不会提醒任何会话，去设置页加第一个词才启用`)
    记账(`库若为空是正常的：先把纪要/原文放进写入池并跑一次入库，再用检索工具验证`)
    触发器收摊 = 注册触发器(ctx, 记账)
    return () => { if (触发器收摊) { try { 触发器收摊() } catch (e) {} } }
  }, 'memcore: 启动')

  try { ctx.logger.info(`memcore: 已加载，配置文件 ${配置文件}`) } catch (e) {}
}

// ---------------------------------------------------------------------------
// 本地验证用：把纯函数具名导出，方便 node 脚本直接跑逻辑（不启动 DSH）。
// Cordis 只读 name / inject / apply，多余的具名导出不影响插件加载。
// ---------------------------------------------------------------------------
export {
  会话键, 该提醒吗, 是真人消息, 真人正文, 命中触发词,
  节流放行, 记一次提醒, 拟提醒文案, 追加提醒, 取会话id,
  注册触发器, 归一化, 默认配置, 提醒前缀, 提醒后缀,
  固定方式, 固定时机, 源标记, 上次提醒,
  会话清单, 归档集合,
}
