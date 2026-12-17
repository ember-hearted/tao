const $ = (id) => document.getElementById(id)
const main = document.querySelector('main')
const input = document.querySelector('textarea')
const token = document.querySelector('.token input')
const footer = document.querySelector('footer')
const composer = $('composer')
const defaults = { max_images: 4, max_edge: 1568, max_bytes: 5242880 }
let session = crypto.randomUUID()
let run = ''
let busy = false
let model = null
let images = []
let timer

function node(tag, text = '', className = '') {
  const el = document.createElement(tag)
  el.className = className
  el.textContent = text
  return el
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
  const use = document.createElementNS(svg.namespaceURI, 'use')
  use.setAttribute('href', '#' + name)
  svg.append(use)
  return svg
}
function tip(text) {
  clearTimeout(timer)
  const msg = $('tip')
  const modal = [...document.querySelectorAll('dialog[open]')].at(-1)
  ;(modal || document.body).append(msg)
  msg.textContent = text
  msg.hidden = false
  timer = setTimeout(() => (msg.hidden = true), 3000)
}
function action(fn) {
  return async (event) => {
    event?.preventDefault()
    try {
      await fn(event)
    } catch (err) {
      tip(err.message)
    }
  }
}
async function api(path, data, method = data ? 'POST' : 'GET') {
  const res = await fetch(path, {
    method,
    headers: { Authorization: 'Bearer ' + token.value.trim(), 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
  if (!res.ok) {
    if (res.status === 401) throw Error('请检查访问令牌')
    const detail = (await res.json().catch(() => ({}))).detail
    throw Error(typeof detail === 'string' ? detail : '请求失败（' + res.status + '）')
  }
  return res
}
document.querySelectorAll('[data-close]').forEach((b) => (b.onclick = () => b.closest('dialog').close()))
function showThumbs(parent, list, editable = false) {
  parent.replaceChildren()
  list.forEach((url, i) => {
    if (!/^data:image\/(png|jpeg|webp);base64,/i.test(url)) return
    const box = node('span', '', 'thumb'),
      show = node('button'),
      img = node('img')
    img.src = url
    img.alt = '查看图片 ' + (i + 1)
    show.type = 'button'
    show.append(img)
    show.onclick = () => {
      $('preview').querySelector('img').src = url
      $('preview').showModal()
    }
    box.append(show)
    if (editable) {
      const remove = node('button', '', 'remove')
      remove.type = 'button'
      remove.ariaLabel = '移除图片 ' + (i + 1)
      remove.append(icon('close'))
      remove.onclick = () => {
        images.splice(i, 1)
        showThumbs(parent, images, true)
      }
      box.append(remove)
    }
    parent.append(box)
  })
}
$('attach').onclick = () => $('files').click()
let reading = false
async function attach(files) {
  if (reading || busy || !files.length) return
  if (model && !model.input.includes('image')) throw Error('该模型不支持图片')
  const limit = model?.input_limits?.max_images || defaults.max_images
  if (files.length + images.length > limit) throw Error('最多添加 ' + limit + ' 张图片')
  reading = true
  try {
    const urls = await Promise.all(
      files.map(
        (file) =>
          new Promise((resolve, reject) => {
            if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type))
              throw Error('请选择 PNG、JPEG 或 WebP 图片')
            if (file.size > 16 * 1024 * 1024) throw Error('单张图片请控制在 16 MB 以内')
            const reader = new FileReader()
            reader.onload = () => resolve(reader.result)
            reader.onerror = () => reject(Error('图片读取失败'))
            reader.readAsDataURL(file)
          }),
      ),
    )
    images.push(...urls)
    showThumbs($('attachments'), images, true)
  } finally {
    reading = false
  }
}
$('files').onchange = action(() => {
  const files = [...$('files').files]
  $('files').value = ''
  return attach(files)
})
input.onpaste = (event) => {
  const files = [...event.clipboardData.files]
  if (files.length) {
    event.preventDefault()
    attach(files).catch((e) => tip(e.message))
  }
}
function add(text, mine = false, list = []) {
  $('welcome').hidden = true
  main.hidden = false
  const p = node('p', text, mine ? 'mine' : '')
  if (list.length) {
    const gallery = node('span', '', 'gallery')
    showThumbs(gallery, list)
    p.prepend(gallery)
  }
  main.append(p)
  main.scrollTop = main.scrollHeight
  return p
}

const labels = {
  read: '读取文件',
  edit: '编辑文件',
  write: '写入文件',
  bash: '执行命令',
  find: '查找文件',
  grep: '搜索内容',
  ls: '列出目录',
  load_skill: '加载技能',
  skill: '加载技能',
  subagent: '启动子代理',
  task_create: '创建任务',
  task_list: '查看任务',
  im_send: '发送消息',
  im_channels: '查看消息渠道',
  im_history: '查看消息记录',
  task_update: '更新任务',
  schedule_create: '创建定时任务',
  schedule_list: '查看定时任务',
  schedule_cancel: '取消定时任务',
}
function approval(event) {
  const card = node('div', '', 'process')
  card.append(
    '请求批准 · ' + (labels[event.tool_name] || event.tool_name),
    node('pre', JSON.stringify(event.args, null, 2)),
  )
  const reply = (allow) =>
    action(async () => {
      const controls = [...card.querySelectorAll('button')]
      controls.forEach((b) => (b.disabled = true))
      try {
        await api('/runs/' + run + '/approvals/' + encodeURIComponent(event.id), { allow })
        card.replaceChildren(allow ? '已批准' : '已拒绝')
      } catch (err) {
        controls.forEach((b) => (b.disabled = false))
        throw err
      }
    })
  const allow = node('button', '允许一次', 'primary'),
    deny = node('button', '拒绝')
  allow.onclick = reply(true)
  deny.onclick = reply(false)
  card.append(deny, allow)
  main.append(card)
}
function renderer() {
  const calls = new Map()
  let text = '',
    thought = '',
    frame,
    answer,
    thinking,
    preview
  function flush() {
    cancelAnimationFrame(frame)
    frame = null
    const follow = main.scrollHeight - main.scrollTop - main.clientHeight < 48
    if (thought) {
      if (!thinking) {
        const details = node('details'),
          summary = node('summary')
        preview = node('span')
        summary.append('思考过程', preview, icon('down'))
        thinking = node('div')
        details.append(summary, thinking)
        main.append(details)
      }
      thinking.append(thought)
      preview.textContent = (preview.textContent + thought).slice(-180).replace(/\s+/g, ' ')
      preview.scrollLeft = preview.scrollWidth
      thought = ''
    }
    if (text) {
      if (!answer) {
        answer = node('p')
        main.append(answer)
      }
      answer.append(text)
      text = ''
    }
    if (follow) main.scrollTop = main.scrollHeight
  }
  function event(e) {
    if (e.type === 'message_update') {
      text += e.delta || ''
      thought += e.thinking_delta || ''
      frame ??= requestAnimationFrame(flush)
      return
    }
    flush()
    const follow = main.scrollHeight - main.scrollTop - main.clientHeight < 48
    if (e.type === 'agent_start') footer.textContent = '生成中'
    if (e.type === 'message_start' && e.role === 'assistant') answer = thinking = preview = null
    if (e.type === 'message_end' && e.message?.role === 'assistant') {
      if (!answer && e.message.content) add(e.message.content)
      if (e.message.images?.length) add('', false, e.message.images)
    }
    if (e.type === 'tool_execution_start') {
      const label = labels[e.tool_name] || e.tool_name
      const row = node('div', label + ' · 执行中', 'process')
      calls.set(e.tool_call_id, { row, label })
      main.append(row)
    }
    if (e.type === 'tool_execution_end') {
      const item = calls.get(e.tool_call_id)
      if (item)
        item.row.textContent =
          item.label + (e.is_error ? ' · 失败' : ' · 已完成') + ' · ' + e.duration_ms + ' 毫秒'
    }
    if (e.type === 'approval_request') approval(e)
    if (e.type === 'agent_end')
      footer.textContent = { completed: '已完成', aborted: '已停止' }[e.status] || '生成失败'
    if (follow) main.scrollTop = main.scrollHeight
  }
  return { event, flush }
}
async function stream() {
  const render = renderer()
  let last = 0,
    failures = 0
  try {
    while (true) {
      let buffer = ''
      try {
        const response = await api('/runs/' + run + '/events?format=tao&since=' + last)
        for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
          buffer += chunk
          let end
          while ((end = buffer.indexOf('\n\n')) >= 0) {
            const frame = buffer.slice(0, end)
            buffer = buffer.slice(end + 2)
            if (frame.includes('event: gap\n')) throw Error('部分记录已过期，请查看会话概览')
            const data = frame.match(/^data: (.+)$/m)
            if (!data) continue
            const event = JSON.parse(data[1])
            render.event(event)
            last = Number(frame.match(/^id: (\d+)$/m)?.[1] || last)
            if (event.type === 'agent_end') return
          }
        }
        throw new TypeError('连接中断')
      } catch (err) {
        if (!(err instanceof TypeError) || ++failures > 2) throw err
        await new Promise((resolve) => setTimeout(resolve, 500 * failures))
      }
    }
  } finally {
    render.flush()
  }
}
function clearDraft() {
  images = []
  $('attachments').replaceChildren()
  input.value = ''
  input.style.height = ''
}
$('reset').onclick = () => {
  if (reading) return
  session = crypto.randomUUID()
  main.replaceChildren()
  main.hidden = true
  $('welcome').hidden = false
  clearDraft()
  footer.textContent = '新会话'
  input.focus()
}
$('stop').onclick = action(() => api('/runs/' + run + '/abort', {}))
input.oninput = () => {
  input.style.height = 'auto'
  input.style.height = input.scrollHeight + 'px'
}
input.onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    composer.requestSubmit()
  }
}
function toggleBusy(active) {
  busy = active
  for (const id of ['reset', 'config', 'attach']) $(id).disabled = active
  token.disabled = active
  $('stop').hidden = !run
  $('send').ariaLabel = $('send').title = run ? '追加' : '发送'
}
composer.onsubmit = action(async () => {
  const text = input.value.trim()
  if (reading) return tip('正在读取图片')
  if (!text && !images.length) return
  if (busy) {
    if (!run || images.length) return
    await api('/runs/' + run + '/steer', { text })
    add(text, true)
    if (input.value.trim() === text) clearDraft()
    return
  }
  toggleBusy(true)
  try {
    footer.textContent = '正在连接'
    input.readOnly = true
    const res = await api('/sessions/' + session + '/runs', { text, images, model_id: model?.id || null })
    run = (await res.json()).run
    add(text, true, images)
    clearDraft()
    input.readOnly = false
    toggleBusy(true)
    await stream()
  } catch (err) {
    footer.textContent = '请求失败'
    throw err
  } finally {
    input.readOnly = false
    run = ''
    toggleBusy(false)
    main.querySelectorAll('.process button').forEach((b) => (b.disabled = true))
  }
})

const modelForm = $('model-form'),
  fields = modelForm.elements,
  picker = $('picker')
let models = []
function activeModel(next) {
  model = next
  $('active-model').textContent = model?.id || '默认模型'
  $('models').close()
}
function selectModel(create = false) {
  const selected = models.find((m) => m.id === picker.value)
  const config = selected || {
    id: '',
    provider: 'openai',
    base_url: '',
    model: '',
    window: 128000,
    input: ['text'],
    input_limits: defaults,
  }
  for (const key of ['id', 'provider', 'base_url', 'model', 'window'])
    fields.namedItem(key).value = config[key]
  for (const key in defaults) fields.namedItem(key).value = config.input_limits?.[key] ?? defaults[key]
  fields.namedItem('id').readOnly = !!selected
  fields.image.checked = config.input.includes('image')
  fields.image.onchange()
  $('fields').hidden = $('save-model').hidden = !selected && !create
  $('remove-model').hidden = !selected
  $('remove-model').textContent = '移除模型'
  $('use-model').hidden = create
  $('use-model').textContent = selected ? '使用此模型' : '使用默认模型'
  if (create) fields.namedItem('id').focus()
}
fields.image.onchange = () => {
  const limits = modelForm.querySelector('fieldset')
  limits.hidden = limits.disabled = !fields.image.checked
}
picker.onchange = () => selectModel()
$('new-model').onclick = () => {
  picker.selectedIndex = -1
  selectModel(true)
}
$('config').onclick = action(async () => {
  models = await (await api('/models')).json()
  picker.replaceChildren(
    new Option('默认模型（跟随启动设置）', ''),
    ...models.map((m) => new Option(m.id, m.id)),
  )
  if (models.some((m) => m.id === model?.id)) picker.value = model.id
  selectModel()
  $('models').showModal()
})
$('use-model').onclick = () => activeModel(models.find((m) => m.id === picker.value) || null)
$('remove-model').onclick = action(async () => {
  if ($('remove-model').textContent !== '确认移除') {
    $('remove-model').textContent = '确认移除'
    return
  }
  const id = picker.value
  await api('/models/' + encodeURIComponent(id), undefined, 'DELETE')
  if (model?.id === id) activeModel(null)
  $('models').close()
  tip('已移除模型')
})
modelForm.onsubmit = action(async () => {
  const value = (k) => fields.namedItem(k).value.trim()
  const config = {
    id: value('id'),
    provider: value('provider'),
    base_url: value('base_url'),
    model: value('model'),
    window: Number(value('window')),
    input: fields.image.checked ? ['text', 'image'] : ['text'],
    input_limits: Object.fromEntries(Object.keys(defaults).map((k) => [k, Number(value(k))])),
  }
  if (picker.selectedIndex === -1 && models.some((m) => m.id === config.id)) throw Error('配置名称已存在')
  await api('/models', config, 'PUT')
  activeModel(config)
  tip('已保存模型')
})

const items = $('items'),
  tabs = [...document.querySelectorAll('[data-tab]')]
let overview
async function loadOverview() {
  overview = await (await api('/sessions/' + session + '/overview')).json()
}
function tasks(rows, parent = null, depth = 0) {
  for (const task of rows.filter((t) => (t.parent_id || null) === parent)) {
    const row = node('div', task.title, 'row')
    row.style.paddingLeft = Math.min(depth, 6) * 14 + 'px'
    if (task.state === 'done') row.append(' · 已完成')
    else {
      const button = node('button', '完成整树')
      button.onclick = action(async () => {
        button.disabled = true
        try {
          await api('/sessions/' + session + '/tasks/' + encodeURIComponent(task.id) + '/complete', {})
          await loadOverview()
          showTab('tasks')
          tip('已完成任务及其子任务')
        } finally {
          button.disabled = false
        }
      })
      row.append(button)
    }
    items.append(row)
    tasks(rows, task.id, depth + 1)
  }
}
function showTab(tab) {
  for (const button of tabs) button.ariaPressed = String(button.dataset.tab === tab)
  items.replaceChildren()
  const rows = overview[tab]
  if (tab === 'messages') {
    for (const m of rows) {
      const row = node('div', m.content, 'row')
      row.prepend(node('small', m.source==='schedule' ? '定时任务' : { assistant: 'Tao', user: '你', toolResult: '工具' }[m.role] || m.role))
      if (m.images?.length) {
        const gallery = node('div', '', 'gallery')
        showThumbs(gallery, m.images)
        row.append(gallery)
      }
      items.append(row)
    }
  } else if (tab === 'jobs') {
    const targets = {new:'每次新建对话',new_once:'复用独立对话',this_session:'指定对话'}
    items.append(node('h3','工作区定时任务'))
    for (const job of rows) {
      const row = node('div',job.title,'row')
      const period = job.every_seconds ? ' · 每 ' + job.every_seconds + ' 秒' : ''
      row.append(node('small',new Date(job.due).toLocaleString('zh-CN') + period + ' · ' + targets[job.target]))
      items.append(row)
    }
    if (!rows.length) items.append(node('small','暂无待执行任务'))
    items.append(node('h3','最近投递'))
    for (const receipt of overview.receipts) {
      const row = node('details')
      const state = {pending:'等待处理',done:'已完成',failed:'执行失败'}[receipt.state]
      row.append(node('summary',receipt.title + ' · ' + state))
      row.append(node('small',new Date(receipt.due*1000).toLocaleString('zh-CN')))
      if(receipt.answer)row.append(node('div',receipt.answer,'row'))
      items.append(row)
    }
    if (!overview.receipts.length) items.append(node('small','暂无投递'))
  } else tasks(rows)
  if (!items.childElementCount) items.append(node('small', '暂无记录'))
  items.scrollTop = 0
}
for (const t of tabs) t.onclick = action(async () => {
  if(t.dataset.tab === 'jobs')Object.assign(overview,await (await api('/schedules')).json())
  showTab(t.dataset.tab)
})
$('overview').onclick = action(async () => {
  await loadOverview()
  showTab('messages')
  $('summary').showModal()
})

const resize = $('resize')
let width = 820
function applyWidth(value) {
  const max = Math.max(560, innerWidth - 30)
  width = Math.min(max, Math.max(560, Math.round(value)))
  $('chat').style.setProperty('--w', width + 'px')
  resize.setAttribute('aria-valuenow', width)
  resize.setAttribute('aria-valuemin', 560)
  resize.setAttribute('aria-valuemax', max)
}
resize.onpointerdown = (e) => resize.setPointerCapture(e.pointerId)
resize.onpointermove = (e) => {
  if (resize.hasPointerCapture(e.pointerId)) applyWidth(e.clientX * 2 - innerWidth)
}
resize.ondblclick = () => applyWidth(820)
resize.onkeydown = (e) => {
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault()
    applyWidth(width + (e.key === 'ArrowRight' ? 30 : -30))
  }
}
function fit() {
  if (innerWidth > 650) applyWidth(width)
}
window.addEventListener('resize', fit)
fit()
