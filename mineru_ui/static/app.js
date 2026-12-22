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
  mdDirty: false,
  jsonDirty: false,
  mdObserver: null,
  jsonObserver: null,
  alignToken: 0,
  fileSelected: new Set(),
  taskSelected: new Set(),
  pollTimer: null,
  parseOpen: false,
  stagedFiles: [],
  stagedUploading: false,
  submittingIds: new Set(),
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
  tierSelect: $('tierSelect'),
  workspace: document.querySelector('.workspace'),
  parsePage: $('parsePage'),
  parseBack: $('parseBack'),
  parseDropzone: $('parseDropzone'),
  parseMsg: $('parseMsg'),
  parseFileCount: $('parseFileCount'),
  parsePendingCount: $('parsePendingCount'),
  parseSettingsMeta: $('parseSettingsMeta'),
  parseSummaryTitle: $('parseSummaryTitle'),
  parseFilesEmpty: $('parseFilesEmpty'),
  parseFileList: $('parseFileList'),
  parseChooseBtn: $('parseChooseBtn'),
  parseSubmit: $('parseSubmit'),
  parseClearDone: $('parseClearDone'),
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
  taskBatchDownload: $('taskBatchDownload'),
  taskDeleteSelected: $('taskDeleteSelected'),
  taskClearAll: $('taskClearAll'),
  leftPane: document.querySelector('.left-pane'),
  fileSelectAll: $('fileSelectAll'),
  fileSelectionInfo: $('fileSelectionInfo'),
  fileBatchDownload: $('fileBatchDownload'),
  fileDeleteSelected: $('fileDeleteSelected'),
  fileClearAll: $('fileClearAll'),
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
  const allSelected = S.tasks.length > 0 && S.tasks.every((t) => S.taskSelected.has(t.task_id))
  const someSelected = S.tasks.some((t) => S.taskSelected.has(t.task_id))
  if (el.taskSelectAll) {
    el.taskSelectAll.checked = allSelected
    el.taskSelectAll.indeterminate = !allSelected && someSelected
  }
  if (el.taskDeleteSelected) el.taskDeleteSelected.disabled = S.taskSelected.size === 0
  if (el.taskBatchDownload) {
    el.taskBatchDownload.disabled = !S.tasks.some((t) => S.taskSelected.has(t.task_id) && t.status === 'completed')
  }
  el.taskCount.textContent = String(S.tasks.length)
  if (!S.tasks.length) {
    el.taskList.innerHTML = '<div class="empty">还没有任务</div>'
    return
  }
  // 队列管理：最新的任务在最上面（按创建/上传时间倒序）
  const sorted = sortTasksNewestFirst(S.tasks)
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
      <input type="checkbox" class="task-check" ${S.taskSelected.has(task.task_id) ? 'checked' : ''} title="选择任务">
      <div class="task-main">
        <div class="task-name" title="${escapeHtml(task.filename || '')}">${escapeHtml(task.filename || task.task_id)}</div>
        <div class="task-meta">
          <span class="task-size">${formatSize(task.size)}${queueInfo}</span>
          <span class="task-time">${escapeHtml(taskTimeText(task))}</span>
          ${external ? '<span class="badge external" title="直接调用引擎 API 创建的任务">API</span>' : ''}
          <span class="badge ${escapeHtml(status)}" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
        </div>
        ${reason}
        <div class="progress-bar"><i style="width:${Number(task.progress) || 0}%"></i></div>
      </div>
      <button class="task-del" type="button" title="移除任务记录">
        <svg viewBox="0 0 24 24"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v5M14 11v5"/></svg>
      </button>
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
      if (!confirm(`移除「${task.filename || task.task_id}」？仅从本界面移除记录，不删除引擎侧解析结果。`)) return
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
  const allIds = new Set(S.tasks.map((t) => t.task_id))
  const ids = [...S.taskSelected].filter((id) => allIds.has(id))
  if (!ids.length) return
  if (!confirm(`移除选中的 ${ids.length} 个任务记录？仅从本界面移除，不删除引擎侧解析结果。`)) return
  for (const id of ids) {
    try { await fetch(`/api/task/${id}`, { method: 'DELETE' }) } catch (e) { /* continue */ }
  }
  S.taskSelected.clear()
  await refreshTasks()
}

function downloadSelectedTasks() {
  const ids = S.tasks
    .filter((t) => S.taskSelected.has(t.task_id) && t.status === 'completed')
    .map((t) => t.task_id)
  if (!ids.length) return
  window.open(`/api/download?task_ids=${encodeURIComponent(ids.join(','))}`, '_blank')
}

async function clearAllTasks() {
  const ids = S.tasks.map((t) => t.task_id)
  if (!ids.length) return
  if (!confirm(`清空全部 ${ids.length} 个任务记录？仅从本界面移除，不删除引擎侧解析结果。`)) return
  for (const id of ids) {
    try { await fetch(`/api/task/${id}`, { method: 'DELETE' }) } catch (e) { /* continue */ }
  }
  S.taskSelected.clear()
  S.fileSelected.clear()
  S.selected = null
  clearPdf('选择左侧任务，或上传文件开始解析')
  await refreshTasks()
}

async function removeTasksByIds(ids) {
  for (const id of ids) {
    try { await fetch(`/api/task/${encodeURIComponent(id)}`, { method: 'DELETE' }) } catch (e) { /* continue */ }
  }
}

async function deleteSelectedFilesFromDrawer() {
  const existing = new Set(S.tasks.map((t) => t.task_id))
  const ids = [...S.fileSelected].filter((id) => existing.has(id))
  if (!ids.length) return
  if (!confirm(`移除选中的 ${ids.length} 个任务记录？仅从本界面移除，不删除引擎侧解析结果。`)) return
  await removeTasksByIds(ids)
  S.fileSelected.clear()
  for (const id of ids) S.taskSelected.delete(id)
  if (ids.includes(S.selected)) {
    S.selected = null
    clearPdf('选择左侧任务，或上传文件开始解析')
  }
  await refreshTasks()
  renderFileList()
}

async function clearAllTasksFromDrawer() {
  const ids = S.tasks.map((t) => t.task_id)
  if (!ids.length) return
  if (!confirm(`清空全部 ${ids.length} 个任务记录？仅从本界面移除，不删除引擎侧解析结果。`)) return
  await removeTasksByIds(ids)
  S.taskSelected.clear()
  S.fileSelected.clear()
  S.selected = null
  clearPdf('选择左侧任务，或上传文件开始解析')
  await refreshTasks()
  renderFileList()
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

// 兼容 Unix 秒/毫秒与 ISO 字符串（引擎时间多为无时区本地时间）
function parseTaskTimeMs(value) {
  if (value === null || value === undefined || value === '') return NaN
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return NaN
    return value < 1e12 ? value * 1000 : value
  }
  const text = String(value).trim()
  if (!text) return NaN
  if (/^\d+(\.\d+)?$/.test(text)) {
    const num = Number(text)
    if (!Number.isFinite(num) || num <= 0) return NaN
    return num < 1e12 ? num * 1000 : num
  }
  const ms = Date.parse(text)
  return Number.isNaN(ms) ? NaN : ms
}

function formatDateTimeMs(ms) {
  if (Number.isNaN(ms)) return '-'
  const d = new Date(ms)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

// 排序用“最新”时间：优先创建/上传时间，其次开始/结束/缓存时间
function taskSortTimeMs(task) {
  if (!task || typeof task !== 'object') return 0
  const candidates = [task.created_at, task.upload_time, task.start_time, task.end_time, task.cached_at]
  for (const value of candidates) {
    const ms = parseTaskTimeMs(value)
    if (!Number.isNaN(ms)) return ms
  }
  return 0
}

function sortTasksNewestFirst(tasks) {
  return [...(tasks || [])].sort((a, b) => taskSortTimeMs(b) - taskSortTimeMs(a))
}

function taskStartTimeText(task) {
  const start = parseTaskTimeMs(task?.start_time ?? task?.startTime)
  return Number.isNaN(start) ? '-' : formatDateTimeMs(start)
}

// 转换耗时（秒）：优先 processing_time，否则结束时间 - 开始时间；处理中按当前时间计算
function taskDurationSeconds(task, nowMs = Date.now()) {
  if (!task || typeof task !== 'object') return null
  const raw = task.processing_time
  if (raw !== null && raw !== undefined && raw !== '') {
    const pt = Number(raw)
    if (Number.isFinite(pt) && pt >= 0) return pt
  }
  const start = parseTaskTimeMs(task.start_time ?? task.startTime)
  if (Number.isNaN(start)) return null
  const end = parseTaskTimeMs(task.end_time ?? task.endTime)
  if (!Number.isNaN(end) && end >= start) return (end - start) / 1000
  if (task.status === 'processing') return Math.max(0, (nowMs - start) / 1000)
  return null
}

function taskConversionTimeText(task, nowMs = Date.now()) {
  const seconds = taskDurationSeconds(task, nowMs)
  return seconds === null ? '-' : formatDuration(seconds)
}

function taskTimeText(task) {
  const duration = taskDurationSeconds(task)
  if (duration !== null) return `用时 ${formatDuration(duration)}`
  const waitingStatus = ['uploaded', 'waiting', 'pending', 'queued']
  if (waitingStatus.includes(task.status)) {
    const created = parseTaskTimeMs(task.created_at)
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

const ALLOWED_UPLOAD_EXTS = new Set(['pdf', 'png', 'jpg', 'jpeg', 'bmp', 'webp', 'tif', 'tiff', 'gif'])
const PARSE_UPLOAD_CONCURRENCY = 2

function uploadExtOf(name) {
  const text = String(name || '')
  const dot = text.lastIndexOf('.')
  return dot >= 0 ? text.slice(dot + 1).toLowerCase() : ''
}

function isAllowedUploadFile(file) {
  return ALLOWED_UPLOAD_EXTS.has(uploadExtOf(file?.name))
}

function setParseMsg(text, kind = 'error') {
  if (!el.parseMsg) return
  el.parseMsg.textContent = text || ''
  el.parseMsg.classList.toggle('hidden', !text)
  el.parseMsg.classList.toggle('is-error', kind === 'error')
}

function openParsePage() {
  S.parseOpen = true
  closeDrawer()
  el.workspace?.classList.add('hidden')
  el.parsePage?.classList.remove('hidden')
  renderStagedFiles()
}

function closeParsePage(force = false) {
  if (S.stagedUploading && !force) return
  S.parseOpen = false
  el.parsePage?.classList.add('hidden')
  el.workspace?.classList.remove('hidden')
  if (S.pdfDoc) requestAnimationFrame(() => rerenderVisible())
}

function openParsePicker() {
  if (S.stagedUploading) return
  el.fileInput.value = ''
  el.fileInput.click()
}

function stageFiles(fileList) {
  const files = Array.from(fileList || [])
  if (!files.length || S.stagedUploading) return
  const rejected = []
  for (const file of files) {
    if (!isAllowedUploadFile(file)) {
      rejected.push(file?.name || '未知文件')
      continue
    }
    S.stagedFiles.push({
      id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      file,
      name: file.name || '未命名文件',
      size: Number(file.size) || 0,
      status: 'pending',
      progress: 0,
      errorMsg: '',
      taskId: null,
    })
  }
  if (rejected.length) {
    setParseMsg(`不支持的文件类型：${rejected.join('、')}（仅支持 PDF / 图片）`, 'error')
  } else {
    setParseMsg('')
  }
  renderStagedFiles()
  const last = el.parseFileList?.lastElementChild
  if (last && typeof last.scrollIntoView === 'function') last.scrollIntoView({ block: 'nearest' })
}

function removeStagedFile(id) {
  if (S.stagedUploading) return
  S.stagedFiles = S.stagedFiles.filter((item) => item.id !== id)
  renderStagedFiles()
}

function clearCompletedStaged() {
  if (S.stagedUploading) return
  S.stagedFiles = S.stagedFiles.filter((item) => item.status !== 'done')
  renderStagedFiles()
}

function stagedStateText(item) {
  if (item.status === 'uploading') return `上传中 ${Number(item.progress) || 0}%`
  if (item.status === 'done') return '已提交'
  if (item.status === 'error') return item.errorMsg || '上传失败'
  return '待上传'
}

function renderStagedFiles() {
  const total = S.stagedFiles.length
  const submittable = S.stagedFiles.filter((f) => f.status === 'pending' || f.status === 'error')
  const doneCount = S.stagedFiles.filter((f) => f.status === 'done').length
  if (el.parseFileCount) el.parseFileCount.textContent = `已选文件（${total}）`
  if (el.parsePendingCount) el.parsePendingCount.textContent = `待处理 ${submittable.length}`
  if (el.parseSettingsMeta) el.parseSettingsMeta.textContent = `共 ${total} 个文件 · 待处理 ${submittable.length}`
  if (el.parseSummaryTitle) el.parseSummaryTitle.textContent = total ? `${total} 个文件` : '未选择任何文件'
  if (el.parseFilesEmpty) el.parseFilesEmpty.classList.toggle('hidden', total > 0)
  if (el.parseFileList) el.parseFileList.classList.toggle('hidden', total === 0)

  if (el.parseFileList) {
    el.parseFileList.innerHTML = ''
    for (const item of S.stagedFiles) {
      const row = document.createElement('div')
      row.className = 'parse-file-item'
      const main = document.createElement('div')
      main.className = 'parse-file-main'
      const name = document.createElement('span')
      name.className = 'parse-file-name'
      name.title = item.name
      name.textContent = item.name
      const size = document.createElement('span')
      size.className = 'parse-file-size'
      size.textContent = formatSize(item.size)
      main.append(name, size)
      const state = document.createElement('span')
      state.className = `parse-file-state is-${item.status}`
      state.title = item.errorMsg || ''
      state.textContent = stagedStateText(item)
      row.append(main, state)
      if (!S.stagedUploading && (item.status === 'pending' || item.status === 'error')) {
        const remove = document.createElement('button')
        remove.type = 'button'
        remove.className = 'parse-file-remove'
        remove.textContent = '移除'
        remove.addEventListener('click', () => removeStagedFile(item.id))
        row.append(remove)
      }
      el.parseFileList.append(row)
    }
  }

  if (el.parseSubmit) {
    if (S.stagedUploading) {
      const finished = S.stagedFiles.filter((f) => S.submittingIds.has(f.id) && (f.status === 'done' || f.status === 'error')).length
      el.parseSubmit.textContent = `正在提交 ${finished}/${S.submittingIds.size}…`
    } else {
      el.parseSubmit.textContent = `开始解析（${submittable.length}）`
    }
    el.parseSubmit.disabled = S.stagedUploading || submittable.length === 0
  }
  if (el.parseClearDone) el.parseClearDone.disabled = S.stagedUploading || doneCount === 0
  if (el.parseBack) el.parseBack.disabled = S.stagedUploading
}

function uploadStagedFile(item, tier) {
  return new Promise((resolve) => {
    let finished = false
    const finish = (status, errorMsg = '', taskId = null) => {
      if (finished) return
      finished = true
      item.status = status
      item.errorMsg = errorMsg
      item.taskId = taskId
      if (status === 'done') item.progress = 100
      resolve()
    }
    try {
      const form = new FormData()
      form.append('files', item.file)
      form.append('tier', tier)
      const xhr = new XMLHttpRequest()
      xhr.open('POST', '/api/upload')
      xhr.timeout = 360000
      xhr.upload.onprogress = (event) => {
        if (!event.lengthComputable) return
        item.progress = Math.max(1, Math.min(99, Math.round((event.loaded / (event.total || item.size || 1)) * 100)))
        renderStagedFiles()
      }
      xhr.onload = () => {
        let data = null
        try { data = JSON.parse(xhr.responseText || '{}') } catch (e) { data = null }
        if (xhr.status === 200 && data && Array.isArray(data.task_ids) && data.task_ids.length) {
          finish('done', '', data.task_ids[0])
          return
        }
        if (xhr.status === 200 && data && Array.isArray(data.task_ids)) {
          finish('error', '提交失败：服务端未返回任务 ID')
          return
        }
        const detail = (data && (data.detail || data.error)) || `HTTP ${xhr.status}`
        finish('error', String(detail))
      }
      xhr.onerror = () => finish('error', '网络错误或服务不可达，请重试')
      xhr.ontimeout = () => finish('error', '上传超时，请稍后重试')
      xhr.onabort = () => finish('error', '上传已取消')
      xhr.send(form)
    } catch (e) {
      finish('error', `上传失败：${e.message || '未知错误'}`)
    }
  })
}

async function runStagedUploads(items, limit, worker) {
  let next = 0
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) {
      const item = items[next++]
      await worker(item)
      renderStagedFiles()
    }
  })
  await Promise.all(runners)
}

async function submitStagedFiles() {
  if (S.stagedUploading) return
  const candidates = S.stagedFiles.filter((f) => f.status === 'pending' || f.status === 'error')
  if (!candidates.length) return
  const tier = el.tierSelect ? el.tierSelect.value : 'standard'
  S.stagedUploading = true
  S.submittingIds = new Set(candidates.map((f) => f.id))
  for (const item of candidates) {
    item.status = 'uploading'
    item.progress = 0
    item.errorMsg = ''
    item.taskId = null
  }
  setParseMsg('')
  renderStagedFiles()
  try {
    await runStagedUploads(candidates, PARSE_UPLOAD_CONCURRENCY, (item) => uploadStagedFile(item, tier))
    const succeeded = candidates.filter((f) => f.status === 'done' && f.taskId)
    const failed = candidates.filter((f) => f.status !== 'done' || !f.taskId)
    S.stagedUploading = false
    await refreshTasks()
    if (failed.length === 0 && succeeded.length > 0) {
      const firstTaskId = succeeded[0].taskId
      S.stagedFiles = []
      S.submittingIds = new Set()
      renderStagedFiles()
      closeParsePage()
      if (firstTaskId) await selectTask(firstTaskId)
    } else {
      S.submittingIds = new Set()
      renderStagedFiles()
    }
  } finally {
    if (S.stagedUploading) {
      S.stagedUploading = false
      S.submittingIds = new Set()
      renderStagedFiles()
    }
  }
}

function bindParseEvents() {
  if (el.uploadToggle) el.uploadToggle.addEventListener('click', openParsePage)
  el.parseBack?.addEventListener('click', () => closeParsePage())
  el.parseDropzone?.addEventListener('click', openParsePicker)
  el.parseDropzone?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      openParsePicker()
    }
  })
  el.parseChooseBtn?.addEventListener('click', openParsePicker)
  el.parseSubmit?.addEventListener('click', submitStagedFiles)
  el.parseClearDone?.addEventListener('click', clearCompletedStaged)

  const zone = el.parseDropzone
  const setActive = (active) => zone?.classList.toggle('dragover', active)
  if (zone) {
    zone.addEventListener('dragover', (e) => {
      if (!S.parseOpen) return
      e.preventDefault()
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
      setActive(true)
    })
    zone.addEventListener('dragleave', (e) => {
      if (e.target === zone || !zone.contains(e.relatedTarget)) setActive(false)
    })
    zone.addEventListener('drop', (e) => {
      e.preventDefault()
      e.stopPropagation()
      setActive(false)
      if (S.parseOpen && e.dataTransfer?.files?.length) stageFiles(e.dataTransfer.files)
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
  S.mdDirty = true
  S.jsonDirty = true
  setResultMessage('加载解析结果…')
  renderTasks()
  try {
    const task = await (await api(`/api/task/${taskId}`)).json()
    if (S.selected !== taskId) return
    el.sourceTitle.textContent = task.filename || taskId
    const jobs = []
    if (task.external && !task.source_available) {
      clearPdf(task.result_cached
        ? '外部 API 任务没有本地源文件；解析结果已缓存到 08，可在右侧查看'
        : '外部 API 任务没有本地源文件，可在右侧查看解析结果')
    } else {
      jobs.push(loadPdf(taskId).catch((e) => clearPdf(`PDF 加载失败：${e.message}`)))
    }
    if (task.status === 'completed') {
      if (task.result_path) {
        jobs.push(loadResult(taskId).catch(() => {}))
      } else {
        setResultMessage(task.message || '该任务的结果未保留，无法预览')
      }
    } else if (task.status === 'lost') {
      setResultMessage('引擎已重启，任务记录已丢失；结果目录可能仍在磁盘，但当前接口无法定位。需要的话请重新上传解析。')
    } else if (task.status === 'failed') {
      setResultMessage(task.error_message || task.message || '任务失败')
    } else {
      setResultMessage(`任务${STATUS_TEXT[task.status] || task.status}，完成后会自动加载结果…`)
    }
    await Promise.allSettled(jobs)
  } catch (e) {
    if (S.selected !== taskId) return
    clearPdf(`加载失败：${e.message}`)
    setResultMessage(`加载失败：${e.message}`)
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
  if (S.selected !== taskId) { doc.destroy?.(); return }
  S.pdfDoc = doc
  S.pages = Array.from({ length: doc.numPages }, (_, i) => i + 1)
  el.pdfScroll.innerHTML = ''
  const first = await doc.getPage(1)
  if (S.pdfDoc !== doc) return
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

function applyResult(data) {
  S.structured = data.structured || null
  S.structuredDir = data.dir || ''
  S.mdFallback = data.md || ''
  S.jsonText = data.json || data.md || ''
  S.mdDirty = true
  S.jsonDirty = true
  ensureActiveTab()
}

async function loadResult(taskId) {
  S.resultLoadedFor = taskId
  if (RESULT_CACHE.has(taskId)) {
    if (S.selected === taskId) applyResult(RESULT_CACHE.get(taskId))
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
    raw = `<figure class="doc-figure" style="${figureStyle(block)}"><img loading="lazy" decoding="async" src="${assetUrl(block.image_source)}" alt="">${captions ? `<figcaption>${captions}</figcaption>` : ''}</figure>`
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

const PAGE_FILL_ROOT_MARGIN = '1200px 0px'

function pageHeadHtml(kind, pageNo, blockCount) {
  if (kind === 'json') {
    return `<div class="json-page-head" data-page="${pageNo}">第 ${pageNo} 页 · ${blockCount} 块</div>`
  }
  return `<div class="md-page-head" data-page="${pageNo}">第 ${pageNo} 页</div>`
}

function fillPage(section, kind) {
  if (section.dataset.filled === '1') return
  const pages = S.structured?.pages || []
  const page = pages[Number(section.dataset.pageIdx)]
  if (!page) return
  const pageNo = Number(page.page_idx) + 1
  const blocks = page.blocks || []
  const parts = [pageHeadHtml(kind, pageNo, blocks.length)]
  for (let idx = 0; idx < blocks.length; idx += 1) {
    if (kind === 'json') {
      parts.push(`<pre class="json-block" data-page="${pageNo}" data-idx="${idx}">${escapeHtml(JSON.stringify(blocks[idx], null, 1))}</pre>`)
    } else {
      parts.push(`<div class="md-block" data-page="${pageNo}" data-idx="${idx}">${blockHtml(blocks[idx])}</div>`)
    }
  }
  section.innerHTML = parts.join('')
  section.dataset.filled = '1'
}

function buildPageSections(container, kind) {
  const pages = S.structured?.pages || []
  const frag = document.createDocumentFragment()
  pages.forEach((page, index) => {
    const pageNo = Number(page.page_idx) + 1
    const section = document.createElement('div')
    section.className = 'doc-page'
    section.dataset.page = String(pageNo)
    section.dataset.pageIdx = String(index)
    section.dataset.kind = kind
    section.innerHTML = pageHeadHtml(kind, pageNo, (page.blocks || []).length)
    frag.appendChild(section)
  })
  container.innerHTML = ''
  container.appendChild(frag)
}

// 只为可视区域附近的页填充内容；其余页保留占位高度，避免一次渲染 4000+ 块
function observePageSections(container, kind) {
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) fillPage(entry.target, kind)
    }
  }, { root: container, rootMargin: PAGE_FILL_ROOT_MARGIN })
  container.querySelectorAll('.doc-page').forEach((section) => observer.observe(section))
  return observer
}

function fillNearbyPages(container, kind, count = 2) {
  const sections = container.querySelectorAll('.doc-page')
  for (let i = 0; i < Math.min(count, sections.length); i += 1) fillPage(sections[i], kind)
}

function renderMarkdown() {
  S.mdDirty = false
  if (S.mdObserver) { S.mdObserver.disconnect(); S.mdObserver = null }
  if (S.structured) {
    buildPageSections(el.mdView, 'md')
    S.mdObserver = observePageSections(el.mdView, 'md')
    fillNearbyPages(el.mdView, 'md', 2)
    return
  }
  if (S.mdFallback) {
    el.mdView.innerHTML = DOMPurify.sanitize(marked.parse(S.mdFallback))
  } else {
    el.mdView.innerHTML = '<div class="empty">没有 Markdown 结果</div>'
  }
}

function renderJson() {
  S.jsonDirty = false
  if (S.jsonObserver) { S.jsonObserver.disconnect(); S.jsonObserver = null }
  if (S.structured) {
    buildPageSections(el.jsonView, 'json')
    S.jsonObserver = observePageSections(el.jsonView, 'json')
    fillNearbyPages(el.jsonView, 'json', 2)
    el.jsonPre = null
    return
  }
  let text = S.jsonText
  try { text = JSON.stringify(JSON.parse(text), null, 2) } catch (e) { /* keep */ }
  el.jsonView.innerHTML = '<pre id="jsonPre"></pre>'
  el.jsonPre = document.getElementById('jsonPre')
  el.jsonPre.textContent = text || '没有 JSON 结果'
}

function ensureActiveTab() {
  if (S.tab === 'md' && S.mdDirty) renderMarkdown()
  else if (S.tab === 'json' && S.jsonDirty) renderJson()
}

function setResultMessage(message) {
  S.mdDirty = false
  S.jsonDirty = false
  if (S.mdObserver) { S.mdObserver.disconnect(); S.mdObserver = null }
  if (S.jsonObserver) { S.jsonObserver.disconnect(); S.jsonObserver = null }
  el.mdView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`
  el.jsonView.innerHTML = `<pre id="jsonPre"></pre>`
  el.jsonPre = el.jsonView.querySelector('#jsonPre')
  if (el.jsonPre) el.jsonPre.textContent = message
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

// 右栏按“视口顶部所在页”判断：取顶部不高于视口顶部的最后一个页，
// 避免长页滚到中部就误判成下一页
function currentPageFromScroll(container, selector) {
  const nodes = container.querySelectorAll(selector)
  if (!nodes.length) return null
  const top = container.getBoundingClientRect().top + 12
  let best = null
  for (const node of nodes) {
    if (node.getBoundingClientRect().top > top) break
    best = Number(node.dataset.page)
  }
  return best ?? Number(nodes[0].dataset.page)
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
    scrollRightToPage(page)
  })
}

// 跳到右侧对应页：边填边对齐。上方未填充页会按估算高度参与布局，
// 填充后高度变化会把目标页推走，因此短时间重复校正几次。
function alignSectionToTop(container, section, kind) {
  const token = ++S.alignToken
  let attempts = 0
  const align = () => {
    if (S.alignToken !== token) return
    fillPage(section, kind)
    const delta = section.getBoundingClientRect().top - container.getBoundingClientRect().top
    if (Math.abs(delta) > 2) container.scrollTop += delta
    attempts += 1
    if (attempts < 10) setTimeout(align, 80)
  }
  align()
}

function scrollRightToPage(page) {
  ensureActiveTab()
  const container = rightBody()
  const kind = S.tab === 'json' ? 'json' : 'md'
  const section = container.querySelector(`.doc-page[data-page="${page}"]`)
  if (!section) return
  alignSectionToTop(container, section, kind)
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
    const page = currentPageFromScroll(rightBody(), '.doc-page')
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
  ensureActiveTab()
  const target = rightBody().querySelector(`.doc-page[data-page="${S.lastPage}"]`)
  if (target) alignSectionToTop(rightBody(), target, tab === 'json' ? 'json' : 'md')
}

function bindEvents() {
  el.fileInput.addEventListener('change', () => {
    if (S.parseOpen) stageFiles(el.fileInput.files)
    el.fileInput.value = ''
  })
  bindParseEvents()
  el.pdfScroll.addEventListener('scroll', onPdfScroll, { passive: true })
  el.mdView.addEventListener('scroll', onRightScroll, { passive: true })
  el.jsonView.addEventListener('scroll', onRightScroll, { passive: true })
  // 用户一开始手动滚动就停止跳页对齐，避免被程序反复拽回
  ;[el.mdView, el.jsonView].forEach((view) => {
    ;['wheel', 'touchstart'].forEach((evt) => {
      view.addEventListener(evt, () => { S.alignToken += 1 }, { passive: true })
    })
  })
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
    if (el.taskSelectAll.checked) S.tasks.forEach((t) => S.taskSelected.add(t.task_id))
    else S.taskSelected.clear()
    renderTasks()
  })
  el.taskBatchDownload.addEventListener('click', downloadSelectedTasks)
  el.taskDeleteSelected.addEventListener('click', deleteSelectedTasks)
  el.taskClearAll.addEventListener('click', clearAllTasks)
  el.taskFilesBtn.addEventListener('click', () => openDrawer())
  el.fullscreenBtn.addEventListener('click', toggleFullscreen)
  document.addEventListener('fullscreenchange', updateFullscreenButton)
  el.drawerMask.addEventListener('click', closeDrawer)
  el.fileClose.addEventListener('click', closeDrawer)
  el.fileRefresh.addEventListener('click', () => renderFileList())
  el.fileSearch.addEventListener('input', () => renderFileList())
  el.fileUploadBtn.addEventListener('click', () => {
    closeDrawer()
    openParsePage()
    openParsePicker()
  })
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
  el.fileDeleteSelected.addEventListener('click', deleteSelectedFilesFromDrawer)
  el.fileClearAll.addEventListener('click', clearAllTasksFromDrawer)
  el.themeToggle.addEventListener('click', () => {
    const dark = document.body.dataset.theme === 'dark'
    applyTheme(dark ? 'light' : 'dark')
  })
  el.logoutBtn.addEventListener('click', () => {
    window.location.href = '/logout'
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

async function loadUser() {
  try {
    const res = await fetch('/api/auth/me', { credentials: 'same-origin' })
    if (res.status === 401) {
      window.location.href = '/'
      return
    }
    if (!res.ok) return
    const data = await res.json()
    if (data && data.ok) {
      el.userName.textContent = data.display_name || data.username || 'MinerU'
    }
  } catch (e) { /* keep placeholder */ }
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
  el.fileDeleteSelected.disabled = S.fileSelected.size === 0
  if (!rows.length) {
    el.fileList.innerHTML = '<div class="empty">没有文件</div>'
    return
  }
  const sorted = sortTasksNewestFirst(rows)
  for (const task of sorted) {
    const row = document.createElement('div')
    row.className = 'file-row'
    const status = task.status || 'pending'
    const label = STATUS_TEXT[status] || status
    const external = Boolean(task.external)
    const checked = S.fileSelected.has(task.task_id)
    row.innerHTML = DOMPurify.sanitize(`
      <input type="checkbox" class="file-check" ${checked ? 'checked' : ''}>
      <div class="file-row-main">
        <div class="file-row-name" title="${escapeHtml(task.filename || '')}">${escapeHtml(task.filename || task.task_id)}</div>
        <div class="file-row-meta">
          <span class="badge ${escapeHtml(status)}">${escapeHtml(label)}</span>
          <span>${formatSize(task.size)}</span>
          <span>${Number(task.progress) || 0}%</span>
        </div>
        <div class="file-row-times">
          <span class="file-time" title="开始转换时间">开始时间：${escapeHtml(taskStartTimeText(task))}</span>
          <span class="file-time" title="转换耗时（结束时间 − 开始时间）">转换时间：${escapeHtml(taskConversionTimeText(task))}</span>
        </div>
      </div>
      <div class="file-row-actions">
        <button class="mini-btn" data-action="open">打开</button>
        <button class="mini-btn" data-action="download">下载</button>
        <button class="mini-btn danger" data-action="delete">删除</button>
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
      el.fileDeleteSelected.disabled = S.fileSelected.size === 0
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
      if (!confirm(`移除「${task.filename || task.task_id}」？仅从本界面移除记录，不删除引擎侧解析结果。`)) return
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
loadUser()
checkHealth()
refreshTasks()
S.pollTimer = setInterval(refreshTasks, 2000)
