<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
            <button
              v-if="meta.key === 'report'"
              class="link"
              type="button"
              :data-testid="`risk-trace-${row.id}`"
              @click="openRiskTrace(row)"
            >
              风险追溯
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" :required="meta.fields.slice(0, 3).includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="trace" class="modal-backdrop" data-testid="risk-trace-modal" @click.self="closeTrace">
      <div class="modal trace-modal" role="dialog" aria-label="风险编号追溯">
        <h3>风险编号追溯 · {{ trace.reportNo }}</h3>
        <p class="trace-label">风险汇总原文（保持不改写）</p>
        <p class="trace-summary" data-testid="trace-summary">{{ trace.data?.summary_original || '读取中…' }}</p>
        <p v-if="trace.loading" class="trace-hint">正在按汇总原文中的旧评估编号查询独立记录与迁移回执…</p>
        <p v-if="trace.error" class="error-text" data-testid="trace-error">{{ trace.error }}</p>
        <ul class="trace-links" data-testid="trace-links">
          <li v-for="link in trace.data?.links ?? []" :key="link.risk_code" :data-testid="`trace-link-${link.risk_code}`">
            <div class="trace-code">
              <strong>{{ link.risk_code }}</strong>
              <span v-if="link.found" class="trace-ok">
                已解析：{{ link.entry?.status }} · 风险等级 {{ String(link.entry?.['风险等级'] ?? '—') }}
                （id={{ link.entry?.id }}）
              </span>
              <span v-else-if="link.recovery_available" class="trace-warn">
                独立表未查到；迁移回执 {{ link.receipt?.receipt_no }} 仍在，可按此号恢复办理
              </span>
              <span v-else class="trace-bad">未查到评估记录，也没有迁移回执</span>
            </div>
            <div class="trace-actions">
              <button
                v-if="!link.found && link.recovery_available"
                class="btn primary"
                type="button"
                :data-testid="`recover-${link.risk_code}`"
                :disabled="trace.recovering === link.risk_code"
                @click="recoverLink(link)"
              >
                {{ trace.recovering === link.risk_code ? '恢复中…' : '凭回执恢复办理' }}
              </button>
              <span v-if="link.found && link.receipt" class="trace-receipt">回执 {{ link.receipt.receipt_no }}（{{ link.receipt.phase }}）</span>
            </div>
          </li>
        </ul>
        <div class="page-actions">
          <button class="btn" type="button" data-testid="trace-close" @click="closeTrace">关闭</button>
        </div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  getReportRiskLinks,
  listEntries,
  moduleMeta,
  recoverRiskByReceipt,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow, ReportRiskLinks, RiskLink } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const trace = ref<{
  reportId: number
  reportNo: string
  data: ReportRiskLinks | null
  loading: boolean
  error: string
  recovering: string | null
} | null>(null)
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function openRiskTrace(row: EntryRow) {
  trace.value = {
    reportId: Number(row.id),
    reportNo: String(row['报告编号'] ?? row.id),
    data: null,
    loading: true,
    error: '',
    recovering: null,
  }
  try {
    trace.value.data = await getReportRiskLinks(Number(row.id))
  } catch (error) {
    if (trace.value) {
      trace.value.error = error instanceof Error ? error.message : '风险追溯读取失败'
    }
  } finally {
    if (trace.value) trace.value.loading = false
  }
}

function closeTrace() {
  trace.value = null
}

async function recoverLink(link: RiskLink) {
  const current = trace.value
  if (!current) return
  current.recovering = link.risk_code
  current.error = ''
  try {
    const result = await recoverRiskByReceipt(link.risk_code)
    if (!result.ok) throw new Error(result.message || '凭回执恢复失败')
    current.data = await getReportRiskLinks(current.reportId)
    await reload()
  } catch (error) {
    if (trace.value) {
      trace.value.error = error instanceof Error ? error.message : '回执恢复失败'
    }
  } finally {
    if (trace.value) trace.value.recovering = null
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.trace-modal {
  width: min(640px, 100%);
}
.trace-label {
  margin: 12px 0 4px;
  font-size: 12px;
  color: var(--muted);
}
.trace-summary {
  margin: 0 0 12px;
  padding: 10px 12px;
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  line-height: 1.7;
  white-space: pre-wrap;
  word-break: break-all;
}
.trace-hint {
  color: var(--muted);
  font-size: 13px;
}
.trace-links {
  list-style: none;
  margin: 0 0 12px;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.trace-links li {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.trace-code {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
}
.trace-ok { color: #17643a; }
.trace-warn { color: #b54708; }
.trace-bad { color: #b42318; }
.trace-receipt {
  font-size: 12px;
  color: var(--muted);
}
.trace-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
</style>
