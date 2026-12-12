import * as pdfjsLib from './vendor/pdfjs/pdf.min.mjs'

pdfjsLib.GlobalWorkerOptions.workerSrc = '/static/vendor/pdfjs/pdf.worker.min.mjs'

const $ = (id) => document.getElementById(id)

const S = {
  tasks: [],
  selected: null,
  resultLoadedFor: null,
  pdfDoc: null,
  pages: [],
  rendered: new Set(),
  observer: null,
  zoom: 1,
  fitScale: 1,
  lastPage: 1,
  suppressUntil: 0,
  structured: null,
  structuredDir: '',
  mdFallback: '',
  jsonText: '',
  tab: 'md',
  fileSelected: new Set(),
  taskSelected: new Set(),
  pollTimer: null,
}

const el = {
  backendStatus: $('backendStatus'),
  fileInput: $('fileInput'),
  taskList: $('taskList'),
  taskCount: $('taskCount'),
  sourceTitle: $('sourceTitle'),
  pageInfo: $('pageInfo'),
  pdfScroll: $('pdfScroll'),
  mdView: $('mdView'),
  jsonView: $('jsonView'),
  jsonPre: $('jsonPre'),
  copyBtn: $('copyBtn'),
  downloadBtn: $('downloadBtn'),
  zoomIn: $('zoomIn'),
  zoomOut: $('zoomOut'),
  zoomFit: $('zoomFit'),
  uiVersion: $('uiVersion'),
  userName: $('userName'),
  settingsBtn: $('settingsBtn'),
  settingsModal: $('settingsModal'),
  closeSettings: $('closeSettings'),
  themeToggle: $('themeToggle'),
  logoutBtn: $('logoutBtn'),
  sidebarToggle: $('sidebarToggle'),
  appRoot: document.querySelector('.app'),
  uploadToggle: $('uploadToggle'),
  uploadPanel: $('uploadPanel'),
  tierSelect: $('tierSelect'),
  taskFilesBtn: $('taskFilesBtn'),
  fullscreenBtn: $('fullscreenBtn'),
  fileDrawer: $('fileDrawer'),
  drawerMask: $('drawerMask'),
  fileSearch: $('fileSearch'),
  fileRefresh: $('fileRefresh'),
  fileUploadBtn: $('fileUploadBtn'),
  fileClose: $('fileClose'),
  fileList: $('fileList'),
  taskSelectAll: $('taskSelectAll'),
  taskDeleteSelected: $('taskDeleteSelected'),
  taskClearAll: $('taskClearAll'),
  uploadStatus: $('uploadStatus'),
  uploadTitle: $('uploadTitle'),
  uploadHint: $('uploadHint'),
  uploadBar: $('uploadBar'),
  uploadElapsed: $('uploadElapsed'),
  uploadBarWrap: document.querySelector('.upload-bar'),
  leftPane: document.querySelector('.left-pane'),
  fileSelectAll: $('fileSelectAll'),
  fileSelectionInfo: $('fileSelectionInfo'),
  fileBatchDownload: $('fileBatchDownload'),
  engineUrl: $('engineUrl'),
  uiVersionModal: $('uiVersionModal'),
  setOutputDays: $('setOutputDays'),
  setOutputMaxGb: $('setOutputMaxGb'),
  setFailedDays: $('setFailedDays'),
  setTaskDays: $('setTaskDays'),
  setLocalDays: $('setLocalDays'),
  engineUsage: $('engineUsage'),
  saveSettings: $('saveSettings'),
  settingsStatus: $('settingsStatus'),
}

const STATUS_TEXT = {
  uploaded: '待提交',
  waiting: '等待 GPU',
  pending: '等待',
  queued: '排队',
  processing: '解析中',
  completed: '完成',
  failed: '失败',
  lost: '已丢失',
  unreachable: '不可达',
}

function setBackendStatus(ok) {
  el.backendStatus.classList.toggle('ok', ok)
  el.backendStatus.classList.toggle('bad', !ok)
  el.backendStatus.lastChild.textContent = ok ? ' 在线' : ' 离线'
}

async function api(url, options) {
  const res = await fetch(url, options)
  if (!res.ok) {
    let detail = ''
    try { detail = (await res.json()).detail || '' } catch (e) { detail = '' }
    throw new Error(detail || `HTTP ${res.status}`)
  }
  return res
}

async function refreshTasks() {
  try {
    const res = await api('/api/tasks')
    const data = await res.json()
    S.tasks = data.tasks || []
    setBackendStatus(true)
    renderTasks()
    if (!el.fileDrawer.classList.contains('hidden')) renderFileList()
    const selected = S.tasks.find((t) => t.task_id === S.selected)
    if (selected && selected.status === 'completed' && S.resultLoadedFor !== S.selected) {
      await loadResult(S.selected)
    }
  } catch (e) {
    setBackendStatus(false)
  }
}

function renderTasks() {
  const ids = new Set(S.tasks.map((t) => t.task_id))
  for (const id of [...S.taskSelected]) {
    if (!ids.has(id)) S.taskSelected.delete(id)
  }
  const selectableTasks = S.tasks.filter((t) => !t.external)
  const allSelected = selectableTasks.length > 0 && selectableTasks.every((t) => S.taskSelected.has(t.task_id))
  const someSelected = selectableTasks.some((t) => S.taskSelected.has(t.task_id))
  if (el.taskSelectAll) {
    el.taskSelectAll.checked = allSelected
    el.taskSelectAll.indeterminate = !allSelected && someSelected
  }
  if (el.taskDeleteSelected) el.taskDeleteSelected.disabled = S.taskSelected.size === 0
  el.taskCount.textContent = String(S.tasks.length)
  if (!S.tasks.length) {
    el.taskList.innerHTML = '<div class="empty">还没有任务</div>'
    return
  }
  const statusRank = (task) => {
    const status = task.status || 'pending'
    if (status === 'processing') return 0        // 正在解析置顶
    if (['waiting', 'uploaded', 'queued', 'pending'].includes(status)) return 1
    if (status === 'completed') return 2
    return 3
  }
  const sorted = [...S.tasks].sort((a, b) => {
    const rankDiff = statusRank(a) - statusRank(b)
    if (rankDiff !== 0) return rankDiff
    if (a.status === 'queued' && b.status === 'queued') {
      return (a.queue_position || 9999) - (b.queue_position || 9999)
    }
    return (b.created_at || 0) - (a.created_at || 0)
  })
  el.taskList.innerHTML = ''
  for (const task of sorted) {
    const item = document.createElement('div')
    const external = Boolean(task.external)
    item.className = 'task-item status-' + String(task.status || 'pending') + (external ? ' external' : '') + (task.task_id === S.selected ? ' active' : '')
    const status = task.status || 'pending'
    const label = STATUS_TEXT[status] || status
    const queueInfo = task.queued && task.queue_position ? ` · 第 ${task.queue_position} 位` : ''
    let reason = ''
    if (status === 'lost' || status === 'unreachable') {
      reason = '<div class="task-reason">MinerU 上已找不到该任务，可删除</div>'
    } else if (status === 'uploaded' || status === 'waiting' || status === 'failed') {
      const hint = task.message || task.error_message || ''
      if (hint) reason = `<div class="task-reason">${escapeHtml(hint)}</div>`
    }
    item.innerHTML = DOMPurify.sanitize(`
      ${external ? '<span class="task-check-placeholder"></span>' : `<input type="checkbox" class="task-check" ${S.taskSelected.has(task.task_id) ? 'checked' : ''} title="选择任务">`}
      <div class="task-main">
        <div class="task-name" title="${escapeHtml(task.filename || '')}">${escapeHtml(task.filename || task.task_id)}</div>
        <div class="task-meta">
          <span class="task-size">${formatSize(task.size)}${queueInfo}</span>
          <span class="task-time">${escapeHtml(taskTimeText(task))}</span>
          ${external ? '<span class="badge external" title="直接调用 71 API 创建的任务，只读">API</span>' : ''}
          <span class="badge ${escapeHtml(status)}" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
        </div>
        ${reason}
        <div class="progress-bar"><i style="width:${Number(task.progress) || 0}%"></i></div>
      </div>
      ${external ? '<span class="task-del-placeholder"></span>' : `<button class="task-del" type="button" title="删除任务">
        <svg viewBox="0 0 24 24"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v5M14 11v5"/></svg>
      </button>`}
    `)
    const checkEl = item.querySelector('.task-check')
    if (checkEl) checkEl.addEventListener('click', (e) => e.stopPropagation())
    if (checkEl) checkEl.addEventListener('change', (e) => {
      if (e.target.checked) S.taskSelected.add(task.task_id)
      else S.taskSelected.delete(task.task_id)
      renderTasks()
    })
    const delEl = item.querySelector('.task-del')
    if (delEl) delEl.addEventListener('click', async (e) => {
      e.stopPropagation()
      if (!confirm(`删除「${task.filename || task.task_id}」？仅移除本 UI 的记录与源文件。`)) return
      try {
        await fetch(`/api/task/${task.task_id}`, { method: 'DELETE' })
        S.taskSelected.delete(task.task_id)
        await refreshTasks()
        if (S.selected === task.task_id) {
          S.selected = null
          clearPdf('选择左侧任务，或上传文件开始解析')
        }
      } catch (err) {
        alert(`删除失败：${err.message}`)
      }
    })
    item.addEventListener('click', () => selectTask(task.task_id))
    el.taskList.appendChild(item)
  }
}

async function deleteSelectedTasks() {
  const localIds = new Set(S.tasks.filter((t) => !t.external).map((t) => t.task_id))
  const ids = [...S.taskSelected].filter((id) => localIds.has(id))
  if (!ids.length) return
  if (!confirm(`删除选中的 ${ids.length} 个任务记录？`)) return
  for (const id of ids) {
    try { await fetch(`/api/task/${id}`, { method: 'DELETE' }) } catch (e) { /* continue */ }
  }
  S.taskSelected.clear()
  await refreshTasks()
}

async function clearAllTasks() {
  const ids = S.tasks.filter((t) => !t.external).map((t) => t.task_id)
  if (!ids.length) return
  if (!confirm(`清空全部 ${ids.length} 个任务记录？仅移除本 UI 的记录与源文件。`)) return
  for (const id of ids) {
    try { await fetch(`/api/task/${id}`, { method: 'DELETE' }) } catch (e) { /* continue */ }
  }
  S.taskSelected.clear()
  S.fileSelected.clear()
  S.selected = null
  clearPdf('选择左侧任务，或上传文件开始解析')
  await refreshTasks()
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]))
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0))
  if (total < 60) return `${total}s`
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  if (minutes < 60) return `${minutes}m ${rest}s`
  const hours = Math.floor(minutes / 60)
  return `${hours}h ${minutes % 60}m`
}

function taskTimeText(task) {
  if (task.processing_time) return `用时 ${formatDuration(task.processing_time)}`
  const start = task.start_time ? Date.parse(task.start_time) : NaN
  const end = task.end_time ? Date.parse(task.end_time) : NaN
  if (!Number.isNaN(start) && !Number.isNaN(end) && end >= start) {
    return `用时 ${formatDuration((end - start) / 1000)}`
  }
  if (!Number.isNaN(start) && task.status === 'processing') {
    return `用时 ${formatDuration((Date.now() - start) / 1000)}`
  }
  const waitingStatus = ['uploaded', 'waiting', 'pending', 'queued']
  if (waitingStatus.includes(task.status)) {
    const created = typeof task.created_at === 'number'
      ? task.created_at * 1000
      : (task.created_at ? Date.parse(task.created_at) : NaN)
    if (!Number.isNaN(created)) return `等待 ${formatDuration((Date.now() - created) / 1000)}`
  }
  return ''
}

function formatSize(bytes) {
  const n = Number(bytes) || 0
  if (!n) return '-'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

let uploadTicker = null
let uploadStartedAt = 0

function showUploadStatus(title, hint, mode = 'progress') {
  el.uploadStatus.classList.remove('hidden', 'error', 'done')
  el.uploadStatus.classList.toggle('error', mode === 'error')
  el.uploadStatus.classList.toggle('done', mode === 'done')
  el.uploadTitle.textContent = title
  el.uploadHint.textContent = hint || ''
  el.uploadBarWrap.classList.toggle('indeterminate', mode === 'indeterminate')
  if (mode !== 'indeterminate' && mode !== 'progress') el.uploadBar.style.width = '0%'
  if (!uploadTicker) {
    uploadStartedAt = Date.now()
    uploadTicker = setInterval(() => {
      el.uploadElapsed.textContent = `${Math.floor((Date.now() - uploadStartedAt) / 1000)}s`
    }, 500)
  }
}

function hideUploadStatus(delay = 0) {
  const finish = () => {
    if (uploadTicker) { clearInterval(uploadTicker); uploadTicker = null }
    el.uploadStatus.classList.add('hidden')
    el.uploadBarWrap.classList.remove('indeterminate')
  }
  if (delay) setTimeout(finish, delay)
  else finish()
}

function uploadFiles(fileList) {
  const files = Array.from(fileList || [])
  if (!files.length) return
  const form = new FormData()
  for (const f of files) form.append('files', f)
  form.append('tier', el.tierSelect ? el.tierSelect.value : 'standard')
  showUploadStatus(`正在上传：${files[0].name}`, '正在发送文件…', 'progress')
  el.uploadElapsed.textContent = '0s'
  const totalBytes = files.reduce((sum, f) => sum + (f.size || 0), 0)

  const xhr = new XMLHttpRequest()
  xhr.open('POST', '/api/upload')
  xhr.timeout = 360000
  xhr.upload.onprogress = (event) => {
    if (!event.lengthComputable) return
    const pct = totalBytes ? Math.round((event.loaded / totalBytes) * 90) : 35
    el.uploadBar.style.width = `${Math.max(5, Math.min(90, pct))}%`
    el.uploadHint.textContent = `正在发送文件… ${Math.round((event.loaded / totalBytes) * 100)}%`
  }
  xhr.upload.onload = () => {
    el.uploadBar.style.width = '100%'
    showUploadStatus(
      '已提交，等待 GPU 租约 / 模型加载…',
      '严格让卡模式：Aster 分配租约并加载模型，冷启动约 2 分钟，请稍候…',
      'indeterminate'
    )
  }
  xhr.onload = async () => {
    let data = null
    try { data = JSON.parse(xhr.responseText || '{}') } catch (e) { data = null }
    if (xhr.status === 200 && data && Array.isArray(data.task_ids)) {
      el.uploadPanel.classList.add('hidden')
      showUploadStatus('上传完成', '文件已保存在 08，后台会等待 GPU 租约并解析；可以关闭浏览器。', 'done')
      el.uploadBar.style.width = '100%'
      await refreshTasks()
      if (data.task_ids.length) {
        selectTask(data.task_ids[0])
        closeDrawer()
      }
      hideUploadStatus(2500)
      el.fileInput.value = ''
      return
    }
    const detail = (data && (data.detail || data.error)) || `HTTP ${xhr.status}`
    showUploadStatus('上传失败', String(detail), 'error')
    el.uploadElapsed.textContent = '—'
  }
  xhr.onerror = () => showUploadStatus('上传失败', '网络错误或服务不可达，请重试。', 'error')
  xhr.ontimeout = () => showUploadStatus('上传超时', '等待租约/加载超过 6 分钟，请稍后重试。', 'error')
  xhr.send(form)
}

function bindDropTargets() {
  const targets = [el.leftPane, el.uploadPanel].filter(Boolean)
  const setActive = (active) => {
    el.leftPane?.classList.toggle('dragover', active)
    el.uploadPanel?.classList.toggle('dragover', active)
  }
  for (const target of targets) {
    target.addEventListener('dragover', (e) => {
      e.preventDefault()
      e.dataTransfer.dropEffect = 'copy'
      setActive(true)
    })
    target.addEventListener('dragleave', (e) => {
      if (e.target === target) setActive(false)
    })
    target.addEventListener('drop', (e) => {
      e.preventDefault()
      e.stopPropagation()
      setActive(false)
      if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files)
    })
  }
  // 落在页面其它区域时，阻止浏览器直接打开文件
  window.addEventListener('dragover', (e) => { if (e.dataTransfer) e.preventDefault() })
  window.addEventListener('drop', (e) => { if (e.dataTransfer) e.preventDefault() })
}

async function selectTask(taskId) {
  S.selected = taskId
  S.resultLoadedFor = null
  S.structured = null
  S.structuredDir = ''
  S.mdFallback = ''
  S.jsonText = ''
  S.lastPage = 1
  el.mdView.innerHTML = '<div class="empty">加载解析结果…</div>'
  if (el.jsonPre) el.jsonPre.textContent = ''
  renderTasks()
  try {
    const task = await (await api(`/api/task/${taskId}`)).json()
    el.sourceTitle.textContent = task.filename || taskId
    const jobs = []
    if (task.external) {
      clearPdf('外部 API 任务没有本地源文件，可在右侧查看解析结果')
    } else {
      jobs.push(loadPdf(taskId).catch((e) => clearPdf(`PDF 加载失败：${e.message}`)))
    }
    if (task.status === 'completed') jobs.push(loadResult(taskId).catch(() => {}))
    await Promise.allSettled(jobs)
  } catch (e) {
    clearPdf(`加载失败：${e.message}`)
  }
}

function clearPdf(message) {
  if (S.observer) { S.observer.disconnect(); S.observer = null }
  if (S.pdfDoc) { S.pdfDoc.destroy?.(); S.pdfDoc = null }
  S.pages = []
  S.rendered.clear()
  el.pdfScroll.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`
  el.pageInfo.textContent = '- / -'
}

async function loadPdf(taskId) {
  clearPdf('加载 PDF 中…')
  // 直接给 URL，让 pdf.js 按需 Range 读取；不再整份下载进内存
  const doc = await pdfjsLib.getDocument({
    url: `/api/task/${taskId}/source`,
    withCredentials: true,
  }).promise
  S.pdfDoc = doc
  S.pages = Array.from({ length: doc.numPages }, (_, i) => i + 1)
  el.pdfScroll.innerHTML = ''
  const first = await doc.getPage(1)
  const base = first.getViewport({ scale: 1 })
  const width = Math.max(240, el.pdfScroll.clientWidth - 24)
  S.fitScale = width / base.width
  S.zoom = 1
  for (const n of S.pages) {
    const wrap = document.createElement('div')
    wrap.className = 'pdf-page-wrap'
    wrap.dataset.page = String(n)
    wrap.innerHTML = '<canvas></canvas><div class="bbox hidden"></div>'
    el.pdfScroll.appendChild(wrap)
  }
  setupObserver()
  el.pageInfo.textContent = `1 / ${doc.numPages}`
  renderPage(1)
}

function setupObserver() {
  if (S.observer) S.observer.disconnect()
  S.observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) renderPage(Number(entry.target.dataset.page))
    }
  }, { root: el.pdfScroll, rootMargin: '600px 0px' })
  el.pdfScroll.querySelectorAll('.pdf-page-wrap').forEach((w) => S.observer.observe(w))
}

async function renderPage(n) {
  if (!S.pdfDoc || S.rendered.has(n)) return
  S.rendered.add(n)
  const wrap = el.pdfScroll.querySelector(`.pdf-page-wrap[data-page="${n}"]`)
  const canvas = wrap?.querySelector('canvas')
  if (!canvas) return
  const page = await S.pdfDoc.getPage(n)
  const viewport = page.getViewport({ scale: S.fitScale * S.zoom })
  const ratio = window.devicePixelRatio || 1
  canvas.width = Math.floor(viewport.width * ratio)
  canvas.height = Math.floor(viewport.height * ratio)
  canvas.style.width = '100%'
  const ctx = canvas.getContext('2d')
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
  await page.render({ canvasContext: ctx, viewport }).promise
  wrap.style.minHeight = '0'
}

function rerenderVisible() {
  S.rendered.clear()
  const top = el.pdfScroll.getBoundingClientRect().top
  el.pdfScroll.querySelectorAll('.pdf-page-wrap').forEach((wrap) => {
    const rect = wrap.getBoundingClientRect()
    if (rect.bottom > top - 800 && rect.top < window.innerHeight + 800) {
      renderPage(Number(wrap.dataset.page))
    }
  })
}

function scrollPdfToPage(page) {
  const wrap = el.pdfScroll.querySelector(`.pdf-page-wrap[data-page="${page}"]`)
  if (!wrap) return
  S.suppressUntil = Date.now() + 700
  wrap.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function highlight(page, bbox) {
  el.pdfScroll.querySelectorAll('.bbox').forEach((b) => b.classList.add('hidden'))
  if (!Array.isArray(bbox) || bbox.length !== 4) return
  const wrap = el.pdfScroll.querySelector(`.pdf-page-wrap[data-page="${page}"]`)
  const box = wrap?.querySelector('.bbox')
  if (!box) return
  box.style.left = `${bbox[0] * 100}%`
  box.style.top = `${bbox[1] * 100}%`
  box.style.width = `${(bbox[2] - bbox[0]) * 100}%`
  box.style.height = `${(bbox[3] - bbox[1]) * 100}%`
  box.classList.remove('hidden')
}

function assetUrl(relativePath) {
  const prefix = S.structuredDir ? `${S.structuredDir}/` : ''
  return `/api/task/${S.selected}/asset?path=${encodeURIComponent(prefix + relativePath)}`
}

const RESULT_CACHE = new Map()
let mdRenderToken = 0
let jsonRenderToken = 0

function scheduleIdle(fn) {
  // 用 setTimeout 而不是 requestIdleCallback：后者在持续滚动时可能长期不触发，
  // 导致右栏“只渲染了前几页”。每块之间让出主线程即可。
  setTimeout(fn, 0)
}


function applyResult(data) {
  S.structured = data.structured || null
  S.structuredDir = data.dir || ''
  S.mdFallback = data.md || ''
  S.jsonText = data.json || data.md || ''
  renderMarkdown()
  renderJson()
}

async function loadResult(taskId) {
  S.resultLoadedFor = taskId
  if (RESULT_CACHE.has(taskId)) {
    applyResult(RESULT_CACHE.get(taskId))
    return
  }
  // 1) 先取体积较小的 structured_content，立即渲染
  let structured = null
  let dir = ''
  for (const [path, baseDir] of [['structured_content.json', ''], ['vlm/structured_content.json', 'vlm']]) {
    try {
      const res = await fetch(`/api/task/${taskId}/asset?path=${encodeURIComponent(path)}`)
      if (res.ok) {
        const doc = await res.json()
        if (Array.isArray(doc.pages)) {
          structured = doc
          dir = baseDir
          break
        }
      }
    } catch (e) { /* try next */ }
  }
  if (structured) {
    const data = { structured, dir, md: '', json: '' }
    RESULT_CACHE.set(taskId, data)
    if (S.selected === taskId) applyResult(data)
    return
  }
  // 2) 没有 structured 时再回退到 Markdown（大文档可能较慢）
  let md = null
  try {
    md = await (await api(`/api/task/${taskId}/markdown`)).json()
  } catch (e) {
    md = null
  }
  const data = {
    structured: null,
    dir: '',
    md: md?.md_content || '',
    json: md?.txt_content || md?.md_content || '',
  }
  RESULT_CACHE.set(taskId, data)
  if (S.selected === taskId) applyResult(data)
}

async function ensureMarkdown() {
  if (S.mdFallback) return S.mdFallback
  if (!S.selected) return ''
  try {
    const md = await (await api(`/api/task/${S.selected}/markdown`)).json()
    S.mdFallback = md?.md_content || ''
    const cached = RESULT_CACHE.get(S.selected)
    if (cached) cached.md = S.mdFallback
    return S.mdFallback
  } catch (e) {
    return ''
  }
}

function figureStyle(block) {
  const bbox = Array.isArray(block?.bbox) ? block.bbox : null
  if (!bbox || bbox.length !== 4) return 'width:60%; margin-left:auto; margin-right:auto;'
  const width = Math.max(8, Math.min(100, (bbox[2] - bbox[0]) * 100))
  const center = (bbox[0] + bbox[2]) / 2
  let align = 'margin-left:auto; margin-right:auto;'
  if (center < 0.42) align = 'margin-left:0; margin-right:auto;'
  else if (center > 0.58) align = 'margin-left:auto; margin-right:0;'
  return `width:${width.toFixed(1)}%; ${align}`
}

function rewriteRelativeImages(html) {
  return html.replace(/src="([^"]+)"/g, (m, src) => {
    if (/^(https?:|data:|\/api\/|\/static\/)/.test(src)) return m
    return `src="${assetUrl(src)}"`
  })
}

function blockHtml(block) {
  const content = typeof block.content === 'string' ? block.content : ''
  const type = block.type || 'text'
  let raw
  if (type === 'table' && content.trim()) {
    raw = marked.parse(content)
  } else if (block.image_source) {
    const captions = Array.isArray(block.captions)
      ? block.captions.map((c) => marked.parseInline(String(c.content || ''))).join(' ')
      : ''
    raw = `<figure class="doc-figure" style="${figureStyle(block)}"><img loading="lazy" src="${assetUrl(block.image_source)}" alt="">${captions ? `<figcaption>${captions}</figcaption>` : ''}</figure>`
  } else if (type === 'doc_title') {
    raw = `<h1>${marked.parseInline(content)}</h1>`
  } else if (type === 'paragraph_title') {
    raw = `<h2>${marked.parseInline(content)}</h2>`
  } else if (['header', 'footer', 'page_number'].includes(type)) {
    raw = `<div class="muted-line">${marked.parseInline(content)}</div>`
  } else {
    raw = marked.parse(content || '')
  }
  // 所有路径统一清洗（标题/页眉等分支也不能绕过）
  return DOMPurify.sanitize(rewriteRelativeImages(raw))
}

function renderMarkdown() {
  const token = ++mdRenderToken
  if (S.structured) {
    const pages = S.structured.pages || []
    el.mdView.innerHTML = ''
    let pageIdx = 0
    let blockIdx = 0
    let firstChunk = true
    const appendChunk = () => {
      if (token !== mdRenderToken) return
      const parts = []
      let budget = firstChunk ? 160 : 40
      firstChunk = false
      while (pageIdx < pages.length && budget > 0) {
        const page = pages[pageIdx]
        const pageNo = Number(page.page_idx) + 1
        if (blockIdx === 0) {
          parts.push(`<div class="md-page-head" data-page="${pageNo}">第 ${pageNo} 页</div>`)
        }
        const blocks = page.blocks || []
        while (blockIdx < blocks.length && budget > 0) {
          parts.push(`<div class="md-block" data-page="${pageNo}" data-idx="${blockIdx}">${blockHtml(blocks[blockIdx])}</div>`)
          blockIdx += 1
          budget -= 1
        }
        if (blockIdx >= blocks.length) {
          pageIdx += 1
          blockIdx = 0
        }
      }
      if (parts.length) el.mdView.insertAdjacentHTML('beforeend', parts.join(''))
      if (pageIdx < pages.length) scheduleIdle(appendChunk)
    }
    appendChunk()
    return
  }
  if (S.mdFallback) {
    el.mdView.innerHTML = DOMPurify.sanitize(marked.parse(S.mdFallback))
  } else {
    el.mdView.innerHTML = '<div class="empty">没有 Markdown 结果</div>'
  }
}

function renderJson() {
  const token = ++jsonRenderToken
  if (S.structured) {
    const pages = S.structured.pages || []
    el.jsonView.innerHTML = '<div id="jsonPre"></div>'
    const container = el.jsonView.querySelector('#jsonPre')
    el.jsonPre = container
    let pageIdx = 0
    let blockIdx = 0
    let firstChunk = true
    const appendChunk = () => {
      if (token !== jsonRenderToken) return
      const parts = []
      let budget = firstChunk ? 120 : 35
      firstChunk = false
      while (pageIdx < pages.length && budget > 0) {
        const page = pages[pageIdx]
        const pageNo = Number(page.page_idx) + 1
        const blocks = page.blocks || []
        if (blockIdx === 0) {
          parts.push(`<div class="json-page-head" data-page="${pageNo}">第 ${pageNo} 页 · ${blocks.length} 块</div>`)
        }
        while (blockIdx < blocks.length && budget > 0) {
          parts.push(`<pre class="json-block" data-page="${pageNo}" data-idx="${blockIdx}">${escapeHtml(JSON.stringify(blocks[blockIdx], null, 1))}</pre>`)
          blockIdx += 1
          budget -= 1
        }
        if (blockIdx >= blocks.length) {
          pageIdx += 1
          blockIdx = 0
        }
      }
      if (parts.length) container.insertAdjacentHTML('beforeend', parts.join(''))
      if (pageIdx < pages.length) scheduleIdle(appendChunk)
    }
    appendChunk()
    return
  }
  let text = S.jsonText
  try { text = JSON.stringify(JSON.parse(text), null, 2) } catch (e) { /* keep */ }
  el.jsonView.innerHTML = `<pre id="jsonPre"></pre>`
  el.jsonPre = document.getElementById('jsonPre')
  el.jsonPre.textContent = text || '没有 JSON 结果'
}

function nearestPageFromScroll(container, selector) {
  const nodes = container.querySelectorAll(selector)
  if (!nodes.length) return null
  const top = container.getBoundingClientRect().top
  let best = null
  let bestDistance = Infinity
  for (const node of nodes) {
    const distance = Math.abs(node.getBoundingClientRect().top - top - 12)
    if (distance < bestDistance) {
      bestDistance = distance
      best = Number(node.dataset.page)
    }
  }
  return best
}

let pdfRaf = 0
function onPdfScroll() {
  if (pdfRaf) return
  pdfRaf = requestAnimationFrame(() => {
    pdfRaf = 0
    const page = nearestPageFromScroll(el.pdfScroll, '.pdf-page-wrap')
    if (!page || page === S.lastPage) return
    S.lastPage = page
    el.pageInfo.textContent = `${page} / ${S.pages.length}`
    if (Date.now() < S.suppressUntil || !S.structured) return
    S.suppressUntil = Date.now() + 700
    const target = rightBody().querySelector(`[data-page="${page}"]`)
    if (target) target.scrollIntoView({ block: 'start', behavior: 'auto' })
  })
}

function rightBody() {
  return S.tab === 'json' ? el.jsonView : el.mdView
}

let rightRaf = 0
function onRightScroll() {
  if (rightRaf) return
  rightRaf = requestAnimationFrame(() => {
    rightRaf = 0
    if (!S.structured || Date.now() < S.suppressUntil) return
    const page = nearestPageFromScroll(rightBody(), '[data-page]')
    if (!page || page === S.lastPage) return
    S.lastPage = page
    S.suppressUntil = Date.now() + 700
    scrollPdfToPage(page)
  })
}

function onRightClick(event) {
  const block = event.target.closest('.md-block, .json-block')
  if (!block || !S.structured) return
  const page = Number(block.dataset.page)
  const idx = Number(block.dataset.idx)
  rightBody().querySelectorAll('.active').forEach((n) => n.classList.remove('active'))
  block.classList.add('active')
  const pageData = (S.structured.pages || []).find((p) => Number(p.page_idx) + 1 === page)
  const b = pageData?.blocks?.[idx]
  if (b) highlight(page, b.bbox)
  if (Date.now() >= S.suppressUntil) {
    S.suppressUntil = Date.now() + 700
    scrollPdfToPage(page)
  }
}

function switchTab(tab) {
  S.tab = tab
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab))
  el.mdView.classList.toggle('hidden', tab !== 'md')
  el.jsonView.classList.toggle('hidden', tab !== 'json')
  if (S.structured) {
    const target = rightBody().querySelector(`[data-page="${S.lastPage}"]`)
    if (target) target.scrollIntoView({ block: 'start', behavior: 'auto' })
  }
}

function bindEvents() {
  el.fileInput.addEventListener('change', () => uploadFiles(el.fileInput.files))
  bindDropTargets()
  el.pdfScroll.addEventListener('scroll', onPdfScroll, { passive: true })
  el.mdView.addEventListener('scroll', onRightScroll, { passive: true })
  el.jsonView.addEventListener('scroll', onRightScroll, { passive: true })
  el.mdView.addEventListener('click', onRightClick)
  el.jsonView.addEventListener('click', onRightClick)
  el.zoomIn.addEventListener('click', () => { S.zoom = Math.min(2.2, S.zoom + 0.15); rerenderVisible() })
  el.zoomOut.addEventListener('click', () => { S.zoom = Math.max(0.5, S.zoom - 0.15); rerenderVisible() })
  el.zoomFit.addEventListener('click', () => {
    const width = Math.max(240, el.pdfScroll.clientWidth - 24)
    const page = el.pdfScroll.querySelector('.pdf-page-wrap canvas')
    if (page && page.width) S.fitScale = width / (page.width / (window.devicePixelRatio || 1) / S.zoom)
    S.zoom = 1
    rerenderVisible()
  })
  document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)))
  el.copyBtn.addEventListener('click', async () => {
    let text = S.mdFallback
    if (!text) {
      el.copyBtn.textContent = '加载中…'
      text = await ensureMarkdown()
      el.copyBtn.textContent = '复制'
    }
    if (!text) return alert('没有可复制的 Markdown')
    await navigator.clipboard.writeText(text)
    el.copyBtn.textContent = '已复制'
    setTimeout(() => { el.copyBtn.textContent = '复制' }, 1200)
  })
  el.downloadBtn.addEventListener('click', () => {
    if (!S.selected) return alert('请先选择任务')
    window.open(`/api/task/${S.selected}/download`, '_blank')
  })
  el.settingsBtn.addEventListener('click', () => {
    el.settingsModal.classList.remove('hidden')
    loadSettings()
  })
  el.saveSettings.addEventListener('click', saveSettings)
  el.closeSettings.addEventListener('click', () => el.settingsModal.classList.add('hidden'))
  el.settingsModal.addEventListener('click', (e) => {
    if (e.target === el.settingsModal) el.settingsModal.classList.add('hidden')
  })
  el.sidebarToggle.addEventListener('click', () => {
    applySidebar(!el.appRoot.classList.contains('sidebar-collapsed'))
  })
  el.taskSelectAll.addEventListener('change', () => {
    if (el.taskSelectAll.checked) S.tasks.filter((t) => !t.external).forEach((t) => S.taskSelected.add(t.task_id))
    else S.taskSelected.clear()
    renderTasks()
  })
  el.taskDeleteSelected.addEventListener('click', deleteSelectedTasks)
  el.taskClearAll.addEventListener('click', clearAllTasks)
  el.uploadToggle.addEventListener('click', () => el.uploadPanel.classList.toggle('hidden'))
  el.uploadPanel.addEventListener('click', () => el.fileInput.click())
  el.taskFilesBtn.addEventListener('click', () => openDrawer())
  el.fullscreenBtn.addEventListener('click', toggleFullscreen)
  document.addEventListener('fullscreenchange', updateFullscreenButton)
  el.drawerMask.addEventListener('click', closeDrawer)
  el.fileClose.addEventListener('click', closeDrawer)
  el.fileRefresh.addEventListener('click', () => renderFileList())
  el.fileSearch.addEventListener('input', () => renderFileList())
  el.fileUploadBtn.addEventListener('click', () => el.fileInput.click())
  el.fileSelectAll.addEventListener('change', () => {
    const keyword = (el.fileSearch.value || '').trim().toLowerCase()
    const rows = S.tasks.filter((t) => !keyword || String(t.filename || '').toLowerCase().includes(keyword))
    if (el.fileSelectAll.checked) rows.forEach((t) => S.fileSelected.add(t.task_id))
    else rows.forEach((t) => S.fileSelected.delete(t.task_id))
    renderFileList()
  })
  el.fileBatchDownload.addEventListener('click', () => {
    const ids = [...S.fileSelected]
    if (!ids.length) return
    window.open(`/api/download?task_ids=${encodeURIComponent(ids.join(','))}`, '_blank')
  })
  el.themeToggle.addEventListener('click', () => {
    const dark = document.body.dataset.theme === 'dark'
    applyTheme(dark ? 'light' : 'dark')
  })
  el.logoutBtn.addEventListener('click', () => {
    alert('登录由 08 的统一认证（SSO）管理，待接入后从这里退出。')
  })
  window.addEventListener('resize', () => {
    if (!S.pdfDoc) return
    const first = el.pdfScroll.querySelector('.pdf-page-wrap canvas')
    if (!first) return
    const width = Math.max(240, el.pdfScroll.clientWidth - 24)
    S.fitScale = width / (first.width / (window.devicePixelRatio || 1) / S.zoom)
    rerenderVisible()
  })
}

async function loadVersion() {
  try {
    const res = await fetch('/api/version')
    const data = await res.json()
    const version = `v${data.ui_version || '-'}`
    el.uiVersion.textContent = version
    el.uiVersionModal.textContent = version
    el.engineUrl.textContent = '内网 API（已隐藏）'
  } catch (e) { /* keep placeholders */ }
}

function initSidebar() {
  let collapsed = false
  try { collapsed = localStorage.getItem('mineru-ui-sidebar') === 'collapsed' } catch (e) { collapsed = false }
  applySidebar(collapsed)
}

function applySidebar(collapsed) {
  el.appRoot.classList.toggle('sidebar-collapsed', collapsed)
  el.sidebarToggle.setAttribute('aria-pressed', collapsed ? 'true' : 'false')
  try { localStorage.setItem('mineru-ui-sidebar', collapsed ? 'collapsed' : 'open') } catch (e) { /* ignore */ }
}

function initTheme() {
  let saved = 'dark'
  try { saved = localStorage.getItem('mineru-ui-theme') || 'dark' } catch (e) { saved = 'dark' }
  applyTheme(saved)
}

function applyTheme(theme) {
  const dark = theme === 'dark'
  document.body.dataset.theme = dark ? 'dark' : 'light'
  // 「浅色模式」开关：on 表示浅色
  el.themeToggle.classList.toggle('on', !dark)
  el.themeToggle.setAttribute('aria-label', dark ? '切换到浅色模式' : '切换到深色模式')
  try { localStorage.setItem('mineru-ui-theme', theme) } catch (e) { /* ignore */ }
}

function openDrawer() {
  el.fileDrawer.classList.remove('hidden')
  refreshTasks().then(() => renderFileList())
}

function closeDrawer() {
  el.fileDrawer.classList.add('hidden')
}

function toggleFullscreen() {
  if (document.fullscreenElement) {
    document.exitFullscreen?.()
  } else {
    document.documentElement.requestFullscreen?.()
  }
}

function updateFullscreenButton() {
  const active = Boolean(document.fullscreenElement)
  el.fullscreenBtn.title = active ? '退出全屏' : '全屏'
  el.fullscreenBtn.setAttribute('aria-pressed', active ? 'true' : 'false')
}

function renderFileList() {
  const keyword = (el.fileSearch.value || '').trim().toLowerCase()
  el.fileList.innerHTML = ''
  const rows = S.tasks.filter((t) => !keyword || String(t.filename || '').toLowerCase().includes(keyword))
  const existingIds = new Set(S.tasks.map((t) => t.task_id))
  for (const id of [...S.fileSelected]) {
    if (!existingIds.has(id)) S.fileSelected.delete(id)
  }
  const allSelected = rows.length > 0 && rows.every((t) => S.fileSelected.has(t.task_id))
  const someSelected = rows.some((t) => S.fileSelected.has(t.task_id))
  el.fileSelectAll.checked = allSelected
  el.fileSelectAll.indeterminate = !allSelected && someSelected
  el.fileSelectionInfo.textContent = `已选 ${S.fileSelected.size}`
  el.fileBatchDownload.disabled = S.fileSelected.size === 0
  if (!rows.length) {
    el.fileList.innerHTML = '<div class="empty">没有文件</div>'
    return
  }
  const sorted = [...rows].sort((a, b) => (b.created_at || 0) - (a.created_at || 0))
  for (const task of sorted) {
    const row = document.createElement('div')
    row.className = 'file-row'
    const status = task.status || 'pending'
    const label = STATUS_TEXT[status] || status
    const external = Boolean(task.external)
    const checked = S.fileSelected.has(task.task_id)
    row.innerHTML = DOMPurify.sanitize(`
      ${external ? '<span class="task-check-placeholder"></span>' : `<input type="checkbox" class="file-check" ${checked ? 'checked' : ''}>`}
      <div class="file-row-main">
        <div class="file-row-name" title="${escapeHtml(task.filename || '')}">${escapeHtml(task.filename || task.task_id)}</div>
        <div class="file-row-meta">
          <span class="badge ${escapeHtml(status)}">${escapeHtml(label)}</span>
          <span>${formatSize(task.size)}</span>
          <span>${Number(task.progress) || 0}%</span>
        </div>
      </div>
      <div class="file-row-actions">
        <button class="mini-btn" data-action="open">打开</button>
        <button class="mini-btn" data-action="download">下载</button>
        ${external ? '' : '<button class="mini-btn danger" data-action="delete">删除</button>'}
      </div>
    `)
    const fileCheck = row.querySelector('.file-check')
    if (fileCheck) fileCheck.addEventListener('change', (e) => {
      if (e.target.checked) S.fileSelected.add(task.task_id)
      else S.fileSelected.delete(task.task_id)
      const all = rows.every((t) => S.fileSelected.has(t.task_id))
      el.fileSelectAll.checked = all
      el.fileSelectAll.indeterminate = !all && S.fileSelected.size > 0
      el.fileSelectionInfo.textContent = `已选 ${S.fileSelected.size}`
      el.fileBatchDownload.disabled = S.fileSelected.size === 0
    })
    row.querySelector('[data-action="open"]').addEventListener('click', () => {
      selectTask(task.task_id)
      closeDrawer()
    })
    row.querySelector('[data-action="download"]').addEventListener('click', () => {
      if (task.status !== 'completed') return alert('任务尚未完成')
      window.open(`/api/task/${task.task_id}/download`, '_blank')
    })
    const fileDel = row.querySelector('[data-action="delete"]')
    if (fileDel) fileDel.addEventListener('click', async () => {
      if (!confirm(`删除「${task.filename || task.task_id}」？仅移除本 UI 的记录与源文件。`)) return
      try {
        await fetch(`/api/task/${task.task_id}`, { method: 'DELETE' })
        S.fileSelected.delete(task.task_id)
        await refreshTasks()
        renderFileList()
        if (S.selected === task.task_id) {
          S.selected = null
          clearPdf('选择左侧任务，或上传文件开始解析')
        }
      } catch (e) {
        alert(`删除失败：${e.message}`)
      }
    })
    el.fileList.appendChild(row)
  }
}

async function loadSettings() {
  if (!el.setOutputDays) return
  el.settingsStatus.textContent = '加载中…'
  try {
    const data = await (await api('/api/settings')).json()
    const engine = data.engine?.settings || {}
    el.setOutputDays.value = engine.output_days ?? 30
    el.setOutputMaxGb.value = engine.output_max_gb ?? 100
    el.setFailedDays.value = engine.failed_days ?? 7
    el.setTaskDays.value = engine.task_days ?? 30
    el.setLocalDays.value = data.local?.local_task_days ?? 30
    const stats = data.engine?.stats
    el.engineUsage.textContent = stats
      ? `${formatSize(stats.bytes)} / ${stats.dirs} 个目录`
      : '-'
    el.settingsStatus.textContent = data.engine_error ? `引擎设置读取失败：${data.engine_error}` : ''
  } catch (e) {
    el.settingsStatus.textContent = `加载失败：${e.message}`
  }
}

async function saveSettings() {
  el.settingsStatus.textContent = '保存中…'
  const payload = {
    local: { local_task_days: Number(el.setLocalDays.value) || 30 },
    engine: {
      output_days: Number(el.setOutputDays.value) || 30,
      output_max_gb: Number(el.setOutputMaxGb.value) || 100,
      failed_days: Number(el.setFailedDays.value) || 7,
      task_days: Number(el.setTaskDays.value) || 30,
    },
  }
  try {
    const res = await api('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const data = await res.json()
    el.settingsStatus.textContent = data.engine_error
      ? `本机已保存；引擎保存失败：${data.engine_error}`
      : '已保存'
    await loadSettings()
  } catch (e) {
    el.settingsStatus.textContent = `保存失败：${e.message}`
  }
}

async function checkHealth() {
  try {
    const res = await fetch('/health')
    setBackendStatus(res.ok)
  } catch (e) {
    setBackendStatus(false)
  }
}

bindEvents()
initTheme()
initSidebar()
loadVersion()
checkHealth()
refreshTasks()
S.pollTimer = setInterval(refreshTasks, 2000)
