// dsh-memcore（记忆引擎）· 网页半边
//
// 在 DSH「设置」左侧栏加一项「记忆引擎」。五块内容：
//   写入池路径 / 目标会话（勾选 + 手填）/ 提醒设置 / 运行日志 / 高级。
//
// ⚠ 这里不碰会话、不检索、不入库，只往宿主 /dsh-memcore/* 路由读写。
//   真正的逻辑全在 lib/host.js 和 Python 里，只有一份。
// ⚠ 槽位名 'settings.section'：DSH 实测可用的一条设置页注入槽。

window.__ModuleLoader__.load({
  id: 'dsh-memcore',
  factory: (require) => {
    var module = { exports: {} }
    var exports = module.exports

    const React = require('react')
    const inject = ['slots']

    const B = '/dsh-memcore'
    const get = (p) => fetch(B + p, { cache: 'no-store' }).then((r) => r.json()).catch(() => null)
    const post = (p, body) =>
      fetch(B + p, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body || {}),
      }).then((r) => r.json()).catch(() => null)

    const h = React.createElement

    // 样式贴主题变量走，深浅色 / 换皮肤都跟着变
    const S = {
      wrap: {
        padding: '12px 14px 24px', fontSize: 13, lineHeight: 1.7,
        background: 'var(--dsw-alias-bg-layer-1, rgba(255,255,255,.92))',
        border: '1px solid var(--dsw-alias-border-l1, rgba(0,0,0,.08))',
        borderRadius: 12,
      },
      h: { fontSize: 14, fontWeight: 600, margin: '16px 0 8px' },
      dim: { opacity: 0.62, fontSize: 12 },
      card: {
        border: '1px solid var(--dsw-alias-border-l2)', borderRadius: 8,
        padding: '10px 12px', marginBottom: 10,
        background: 'var(--dsw-alias-bg-layer-1)',
      },
      row: { display: 'flex', gap: 10, alignItems: 'flex-start', marginBottom: 8, flexWrap: 'wrap' },
      lab: { minWidth: 150, paddingTop: 4, fontSize: 12.5 },
      ctl: { flex: '1 1 260px', minWidth: 220 },
      hint: { opacity: 0.6, fontSize: 11.5, marginTop: 3 },
      input: {
        border: '1px solid var(--dsw-alias-border-l2)', borderRadius: 6,
        padding: '4px 8px', fontSize: 12.5, width: '100%', boxSizing: 'border-box',
        background: 'var(--dsw-alias-bg-layer-2, transparent)', color: 'inherit',
      },
      btn: {
        border: '1px solid var(--dsw-alias-border-l2)', borderRadius: 6,
        padding: '5px 12px', fontSize: 12.5, cursor: 'pointer',
        background: 'var(--dsw-alias-bg-layer-2, transparent)', color: 'inherit',
      },
      btnMain: { fontWeight: 600 },
      log: { fontFamily: 'ui-monospace, Consolas, monospace', fontSize: 11.5, whiteSpace: 'pre-wrap', wordBreak: 'break-all' },
      logRow: { padding: '2px 0', borderBottom: '1px dashed var(--dsw-alias-border-l1)' },
      list: { maxHeight: 240, overflow: 'auto', border: '1px solid var(--dsw-alias-border-l1)', borderRadius: 6, padding: '6px 8px' },
      item: { padding: '2px 0', display: 'flex', gap: 8, alignItems: 'baseline' },
      ok: { color: 'inherit' },
      bad: { color: '#c0392b' },
      tag: {
        display: 'inline-block', padding: '1px 7px', borderRadius: 4, fontSize: 11,
        border: '1px solid var(--dsw-alias-border-l2)', opacity: 0.75,
      },
    }

    const 勾 = (值, onChange) =>
      h('input', { type: 'checkbox', checked: !!值, onChange: (e) => onChange(e.target.checked) })
    const 按钮 = (字, onClick, 主, 忙, 忙字) =>
      h('button', { type: 'button', style: 主 ? { ...S.btn, ...S.btnMain } : S.btn,
        disabled: !!忙, onClick }, (忙 && 忙字) ? 忙字 : 字)

    const 会话键 = (v) => {
      const s = String(v == null ? '' : v).trim()
      return s.startsWith('session-') ? s.slice('session-'.length) : s
    }
    const 短id = (id) => {
      const s = String(id == null ? '' : id)
      return s.length <= 8 ? s : s.slice(-8)
    }
    const 题 = (s) => (s && typeof s.标题 === 'string' && s.标题.trim() !== '' ? s.标题 : '（还没起名）')
    /** 逗号 / 空格 / 分号 / 顿号都能当分隔。 */
    const 拆id = (文) => String(文 || '').split(/[\s,;，、]+/).filter((x) => x !== '')

    /** 选目录：DSH Desktop 官方 preload 桥，点按钮弹系统原生目录框，返回单路径或 null。
     *  只在 dsh-app://app 主框架里可用；非桌面端 / 被拒 → undefined。
     *  ⚠ 这个桥是用户手势上下文（点击回调里调），不走 Gateway / whenAccess。 */
    const 选目录 = async () => {
      try {
        const b = typeof window !== 'undefined' && window.__DSH_DIRECTORY_PICKER__
        if (!b || typeof b.pick !== 'function') return undefined
        return await b.pick()
      } catch (e) { return undefined }
    }

    // ---------- 设置页 ----------

    function Section() {
      const [态, 设态] = React.useState(null)
      const [说, 设说] = React.useState('')
      const [忙, 设忙] = React.useState(false)
      const [脏卡, 设脏卡] = React.useState([])   // 哪几张卡有未保存改动（就地显示保存条）

      /** 标某张卡为脏 / 保存后清除。用数组不用 Set，state 要新引用才重渲染。 */
      const 标脏 = (卡) => 设脏卡((旧) => 旧.includes(卡) ? 旧 : [...旧, 卡])
      const 清脏 = (卡) => 设脏卡((旧) => 旧.filter((x) => x !== 卡))
      const [同步话, 设同步话] = React.useState('')
      const [手填, 设手填] = React.useState('')   // 草稿框永远空：填完即并入白名单并清空
      const [入库日志, 设入库日志] = React.useState('')
      const [新词, 设新词] = React.useState('')
      // 入库中：null / 'append' / 'rebuild'——给按钮换「正在…」文字。
      const [入库动作, 设入库动作] = React.useState(null)
      // 同步锁：state 更新是异步的，重渲染前的连点靠它挡住（防呆）。
      const 入库锁 = React.useRef(false)

      const 拉 = React.useCallback(
        () => get('/state').then((r) => {
          if (r && r.ok) 设态(r)
          else 设说('读不到宿主那边的状态（插件加载了吗？重启过 DSH 吗？）')
        }), [])

      React.useEffect(() => { 拉() }, [拉])

      if (!态 || !态.配置) {
        return h('div', { style: S.wrap },
          h('div', { style: S.h }, '记忆引擎'),
          h('div', { style: S.dim }, 说 || '读取中…'))
      }

      const 配置 = 态.配置
      const 目标们 = Array.isArray(配置.目标会话) ? 配置.目标会话 : []
      // 清单 = 扫到的会话 + 白名单里扫不到的手填 ID（都带删除按钮）
      const 扫到们 = Array.isArray(态.会话清单) ? 态.会话清单 : []
      const 扫到键 = 扫到们.map((s) => 会话键(s.id))
      const 手填项 = 目标们.filter((id) => 扫到键.indexOf(会话键(id)) < 0)
        .map((id) => ({ id, 手填: true }))
      // 前端最后一道闸门：系统扫到的会话若没名字（后端取标题为空白/占位），不渲染。
      // 手填项保留（用户主动填的 ID，本来就没标题，必须显示出来才能删）。
      const 全部项 = [...扫到们.filter((s) => 题(s) !== '（还没起名）'), ...手填项]

      /** 改「要点保存」的字段 → 在所属卡片底部亮出保存条。 */
      const 改 = (k, v, 卡) => {
        设态((旧) => ({ ...旧, 配置: { ...旧.配置, [k]: v } }))
        标脏(卡)
      }
      const 已勾 = (id) => 目标们.map(会话键).indexOf(会话键(id)) >= 0

      /** 勾选 → 立刻自动保存（只发「目标会话」补丁，host 的 /save 是合并语义，
       *  不会覆盖别的字段里还没保存的改动）。 */
      const 自动存 = async (补丁) => {
        设同步话('保存中…')
        const r = await post('/save', 补丁)
        if (r && r.ok) {
          设态((旧) => ({ ...旧, 日志: r.日志, 会话清单: r.会话清单 }))
          设同步话('已保存 ✓')
        } else 设同步话('保存失败 ✗')
      }
      /** 清单里勾选 / 删除。删除按会话键匹配，手填的和扫到的都能删。 */
      const 切换 = (id, 要勾) => {
        const 键 = 会话键(id)
        const 下一个 = 要勾
          ? (目标们.map(会话键).indexOf(键) >= 0 ? 目标们 : [...目标们, String(id)])
          : 目标们.filter((x) => 会话键(x) !== 键)
        设态((旧) => ({ ...旧, 配置: { ...旧.配置, 目标会话: 下一个 } }))
        自动存({ 目标会话: 下一个 })
      }
      const 删会话 = (id) => 切换(id, false)

      /** 手填 ID → 并入白名单（去重按会话键），立刻存，然后清空输入框。
       *  ⚠ 输入框永远归空，避免误删已有项；手填项会出现在下面的清单里，带删除按钮。 */
      const 加手填 = () => {
        const 加 = 拆id(手填)
        if (加.length === 0) return
        const 出 = 目标们.slice()
        for (const id of 加) {
          const 键 = 会话键(id)
          if (出.map(会话键).indexOf(键) < 0) 出.push(id)
        }
        设手填('')   // 无论加没加进去都清空
        设态((旧) => ({ ...旧, 配置: { ...旧.配置, 目标会话: 出 } }))
        自动存({ 目标会话: 出 })
      }

      /** 选目录 → 拿到路径就立刻存（合并补丁），并刷新池状态。
       *  null = 用户取消（什么都不做）；undefined = 环境不支持弹框。 */
      const 选池目录 = async () => {
        const p = await 选目录()
        if (p === undefined) { 设同步话('这个环境弹不出目录框'); return }
        if (!p) return
        设态((旧) => ({ ...旧, 配置: { ...旧.配置, 写入池路径: p } }))
        await 自动存({ 写入池路径: p })
        拉()   // 刷池在 / 纪要数 / 会话数
      }

      /** 触发词增删：跟会话勾选一样，点一下立刻发 /save 补丁（合并语义，
       *  不会把别的输入框里还没保存的草稿冲掉）。 */
      const 词们 = Array.isArray(配置.触发词) ? 配置.触发词 : []
      const 改词 = (下一个) => {
        设态((旧) => ({ ...旧, 配置: { ...旧.配置, 触发词: 下一个 } }))
        自动存({ 触发词: 下一个 })
      }
      const 加词 = () => {
        const 加 = String(新词 || '').split(/[\s,，、;；]+/).map((s) => s.trim()).filter((s) => s !== '')
        const 出 = 词们.slice()
        for (const w of 加) if (出.indexOf(w) < 0) 出.push(w.slice(0, 60))
        if (出.length === 词们.length) { 设新词(''); return }
        设新词('')
        改词(出)
      }
      const 删词 = (w) => 改词(词们.filter((x) => x !== w))

      /** 每张卡要保存的字段。只发本卡字段的补丁（host 的 /save 是合并语义，
       *  不会动别的卡里还没保存的草稿）。 */
      const 卡字段 = {
        目标会话: ['目标会话'],
        提醒设置: ['节流分钟', '提醒文案'],
        高级: ['开关', '超时秒', '入库超时秒'],
      }
      const 保存 = async (卡) => {
        设忙(true)
        // 目标会话的勾选/加手填已各自即时存，这里的草稿只有手填输入框；
        // 但手填「添加」也是即时存的，所以这张卡一般不会有脏——保险起见按本卡字段存。
        const 补丁 = {}
        for (const k of (卡字段[卡] || [])) 补丁[k] = 配置[k]
        const r = await post('/save', 补丁)
        if (r && r.ok) {
          设态(r)
          if (卡 === '目标会话') 设手填('')
          清脏(卡)
          设说('')
          设同步话(`${卡}已保存 ✓`)
        } else {
          设说((r && r.说) || '保存失败')
          设同步话('保存失败 ✗')
        }
        设忙(false)
      }

      /** 卡片底部的就地保存条。只有该卡脏了才出现。 */
      const 保存条 = (卡) => 脏卡.includes(卡)
        ? h('div', { style: { display: 'flex', gap: 10, alignItems: 'center',
            marginTop: 10, padding: '8px 10px', border: '1px solid #c0392b',
            borderRadius: 6, background: 'rgba(192,57,43,0.06)' } },
            h('span', { style: { fontWeight: 600, color: '#c0392b', fontSize: 12 } }, '⚠ 本卡有改动未保存'),
            h('span', { style: { ...S.dim, flex: '1 1 auto' } }, '保存后才生效'),
            h('button', { type: 'button', style: { ...S.btn, padding: '3px 12px' },
              onClick: () => 保存(卡) }, '保存设置'))
        : null

      /** 入库：mode=append 增量追加 / rebuild 全量重建（清库重灌）。 */
      const 入库 = async (模式) => {
        // 防呆：锁住后连点直接丢掉，等这次跑完才解锁。
        if (入库锁.current) return
        入库锁.current = true
        设忙(true); 设入库动作(模式); 设入库日志('')
        // 立刻给一句话，别让人对着灰按钮干等——文字在按钮上也有一份。
        设说(模式 === 'rebuild' ? '正在重建中，请稍候…' : '正在入库中，请稍候…')
        let r = null
        try {
          r = await post('/ingest', { mode: 模式 })
        } finally {
          // 不管成功失败 / fetch 抛错，都要解锁并让按钮恢复，绝不卡死在「正在…」。
          入库锁.current = false
          设入库动作(null)
          设忙(false)
        }
        // ⚠ 只刷服务端算出来的东西，**不整体替换 配置** ——
        //   否则路径框里还没按保存的草稿会被这次入库悄悄抹掉。
        if (r) 设态((旧) => ({ ...旧,
          日志: r.日志 || (旧 && 旧.日志),
          会话清单: r.会话清单 || (旧 && 旧.会话清单),
          池在: r.池在, 纪要数: r.纪要数, 会话数: r.会话数, 库在: r.库在,
        }))
        const 名 = 模式 === 'rebuild' ? '重建' : '增量入库'
        if (r && r.ok) {
          设入库日志(r.入库日志 || '')
          设说(`${名}完成：库里共 ${r.总数} 条`)
        } else {
          设入库日志((r && r.入库日志) || '')
          设说((r && r.说) || `${名}失败`)
        }
      }
      /** 插件自检：逐项体检，结果进运行日志。 */
      const 自检 = async () => {
        设忙(true)
        const r = await post('/selftest', {})
        设说((r && r.说) || '自检没回应')
        拉()                   // 刷新日志，把逐项结论记上
        设忙(false)
      }

      const 一行 = (标签, 控件, 说明) =>
        h('div', { style: S.row },
          h('div', { style: S.lab }, 标签),
          h('div', { style: S.ctl }, 控件, 说明 ? h('div', { style: S.hint }, 说明) : null))

      const 状态字 = (在, 好话, 坏话) =>
        h('span', { style: 在 ? S.ok : S.bad }, 在 ? 好话 : 坏话)

      return h('div', { style: S.wrap },
        h('div', { style: S.h }, '记忆引擎'),

        // —— 写入池 ——
        h('div', { style: S.card },
          h('div', { style: { ...S.h, margin: '0 0 8px' } }, '写入池'),
          一行('路径',
            h('div', { style: { display: 'flex', gap: 6, alignItems: 'center' } },
              h('span', { style: { ...S.input, flex: '1 1 auto',
                overflowWrap: 'anywhere', background: 'var(--dsw-alias-bg-layer-2, transparent)' } },
                配置.写入池路径),
              按钮('选择目录', () => 选池目录(), false, 忙))),
          h('div', { style: S.dim },
            状态字(态.池在, '池在 ✓', '⚠ 这个路径现在找不到'),
            `　纪要 ${态.纪要数} 份 · 原文 ${态.会话数} 份　`,
            状态字(态.库在, '库在 ✓', '⚠ 库不见了')),
          h('div', { style: { ...S.dim, marginTop: 4 } },
            `记忆库现有：${态.库条数 != null ? 态.库条数 : '未知'} 条`),
          h('div', { style: S.hint }, `库位置：${态.库路径}　｜　配置文件：${态.配置文件}`),
        ),

        // —— 目标会话（白名单） ——
        h('div', { style: S.card },
          h('div', { style: { ...S.h, margin: '0 0 8px' } }, '目标会话'),
          h('div', { style: S.dim },
            `已勾 ${目标们.length} 个。只有这些会话窗口才会被提醒去调用检索工具；没勾的不会。勾一下立刻生效。`),
          h('div', { style: S.list },
            全部项.length === 0
              ? h('div', { style: S.dim }, '没有会话——去 DSH 开一个会话，或在下面手填 ID')
              : 全部项.map((s) =>
                  h('div', { key: s.id, style: { ...S.item, justifyContent: 'flex-start' } },
                    勾(已勾(s.id), (v) => 切换(s.id, v)),
                    s.手填
                      ? h('span', { style: S.tag }, '手填')
                      : h('span', null, 题(s)),
                    h('span', { style: S.dim }, 短id(s.id)),
                    !s.手填
                      ? h('span', { style: { ...S.dim, color: s.活着 ? 'inherit' : '#c0392b' } },
                          s.活着 ? `（${s.状态}）` : '（没活着）')
                      : null,
                    s.手填
                      ? h('button', { type: 'button', title: '把这个手填 ID 从白名单移除',
                          style: { ...S.btn, marginLeft: 'auto', padding: '1px 7px', fontSize: 11 },
                          onClick: () => 删会话(s.id) }, '删除')
                      : null,
                  ),
                ),
          ),
          一行('手填会话 ID',
            h('div', { style: { display: 'flex', gap: 6, alignItems: 'center' } },
              h('input', { style: { ...S.input, flex: '1 1 220px' },
                placeholder: '粘贴会话 ID，多个用空格 / 逗号 / 顿号分隔',
                value: 手填,
                onChange: (e) => { 设手填(e.target.value); 标脏('目标会话') },
                onKeyDown: (e) => { if (e.key === 'Enter') { e.preventDefault(); 加手填() } } }),
              按钮('添加', () => 加手填(), false, 忙)),
            '输入框永远是空的，防止手滑删掉已有项。填 ID 点「添加」（或回车）→ 并入上面的清单，随即清空；清单里每行末尾有「删除」。'),
          保存条('目标会话'),
        ),

        // —— 提醒设置 ——
        h('div', { style: S.card },
          h('div', { style: { ...S.h, margin: '0 0 8px' } }, '提醒设置'),
          h('div', { style: S.dim },
            '只在上面勾选的会话才会做提醒动作 → 你的消息命中触发词 → 在模型思考前递一句提醒 → 模型自己决定查不查，怎么答。'),

          // 触发词：增删即时保存
          h('div', { style: { ...S.h, margin: '14px 0 4px', fontSize: 13 } }, '触发词'),
          h('div', { style: S.hint },
            '留空 = 永不提醒。当保存的关键词在你发出去的消息里则触发提醒（子串匹配，中文不分词），只扫描你发的话。'),
          h('div', { style: { ...S.row, marginTop: 6 } },
            h('input', {
              style: { ...S.input, flex: '1 1 220px' },
              placeholder: '输入一个词，回车或点「添加」；多个用空格 / 逗号分隔',
              value: 新词,
              onChange: (e) => 设新词(e.target.value),
              onKeyDown: (e) => { if (e.key === 'Enter') { e.preventDefault(); 加词() } },
            }),
            按钮('添加', 加词, false, 忙)),
          h('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 8 } },
            词们.length === 0
              ? h('span', { style: S.dim }, '（还没有触发词，现在不会提醒）')
              : 词们.map((w) =>
                  h('span', { key: w, style: { ...S.tag, display: 'inline-flex', alignItems: 'center', gap: 6, opacity: 1 } },
                    w,
                    h('span', {
                      style: { cursor: 'pointer', fontWeight: 600, opacity: 0.6 },
                      title: '删掉这个词',
                      onClick: () => 删词(w),
                    }, '×')))),

          // 节流：可改
          一行('节流（分钟）',
            h('input', { type: 'number', min: 0, max: 1440, style: S.input,
              value: 配置.节流分钟, onChange: (e) => 改('节流分钟', e.target.value, '提醒设置') }),
            '同一会话，上一次真正提醒后这么久内不再戳。0 = 每次命中都戳。没命中不计时；DSH 重启清零。喜欢多查就调小，怕频繁就调大。'),

          // 文案：只让用户写中间那段；前后防呆壳由程序固定加，界面不展示
          一行('提醒那句话',
            h('textarea', {
              style: { ...S.input, minHeight: 60, resize: 'vertical', lineHeight: 1.6 },
              value: 配置.提醒文案,
              onChange: (e) => 改('提醒文案', e.target.value, '提醒设置'),
            }),
            '这里写的话会在触发提醒时递给模型，推荐让ta自己想一段话贴进来'),
          保存条('提醒设置'),
        ),

        // —— 高级 ——
        h('div', { style: S.card },
          h('div', { style: { ...S.h, margin: '0 0 8px' } }, '高级'),
          一行('提醒开关', 勾(配置.开关, (v) => 改('开关', v, '高级')), '只控制提醒；关掉后两个检索工具仍然能用'),
          一行('检索超时（秒）',
            h('input', { type: 'number', min: 5, max: 120, style: S.input, value: 配置.超时秒,
              onChange: (e) => 改('超时秒', e.target.value, '高级') })),
          一行('入库超时（秒）',
            h('input', { type: 'number', min: 30, max: 900, style: S.input, value: 配置.入库超时秒,
              onChange: (e) => 改('入库超时秒', e.target.value, '高级') })),
          一行('插件自检', 按钮('插件自检', 自检, false, 忙),
            '插件 / 库 / 工具的全面体检自查'),
          一行('增量入库', 按钮('增量入库', () => 入库('append'), false, 忙,
            入库动作 === 'append' ? '正在入库中，请稍候…' : null),
            '在现有的库上追加新记忆，已有的不重复灌'),
          一行('重新跑入库', 按钮('!重建记忆库!', () => 入库('rebuild'), false, 忙,
            入库动作 === 'rebuild' ? '正在重建中，请稍候…' : null),
            '清空整库再从写入池重建，仅在库损坏或换数据时用'),
          h('div', { style: S.hint },
            '纪要线和原文线可以只用一条入库，不必两边都放文件。入库和自检完成后，去下面的「运行日志」看结果。'),
          保存条('高级'),
        ),

        // —— 运行日志 ——
        h('div', { style: S.card },
          h('div', { style: { display: 'flex', gap: 10, alignItems: 'center', margin: '0 0 8px', flexWrap: 'wrap' } },
            h('div', { style: { ...S.h, margin: 0 } }, '运行日志'),
            h('span', { style: S.dim }, `最近 ${(态.日志 || []).length} 条`)),
          (态.日志 || []).length === 0
            ? h('div', { style: S.dim }, '还没有记录。插件加载后会先写一条启动日志。')
            : h('div', { style: S.log },
                (态.日志 || []).slice().reverse().map((条, i) =>
                  h('div', { key: i, style: S.logRow },
                    `${条.时间}  `,
                    h('span', { style: /失败|出错|没拿到|起不来/.test(条.文本) ? S.bad : S.ok }, 条.文本))),
              ),
          入库日志
            ? h('div', { style: { ...S.log, marginTop: 8, maxHeight: 200, overflow: 'auto', opacity: 0.8 } }, 入库日志)
            : null,
        ),

        说 ? h('div', { style: { color: '#c0392b', fontSize: 12.5, marginTop: 8 } }, 说) : null,
        同步话 ? h('div', { style: { ...S.dim, marginTop: 8, fontSize: 12 } }, 同步话) : null,
      )
    }

    function apply(ctx) {
      const slots = ctx.get('slots')
      if (slots === undefined) return
      slots.inject('settings.section', () =>
        slots.register(
          { name: 'settings.section', id: 'memcore', order: 56, label: () => '记忆引擎' },
          Section,
        ),
      )
    }

    exports.apply = apply
    exports.inject = inject
    return module.exports
  },
})
