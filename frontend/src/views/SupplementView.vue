<template>
  <section class="page" data-module="supplement">
    <header class="page-head">
      <div>
        <h2>离线补测与核销</h2>
        <p class="page-desc">
          值班员导入巡检员的离线补测表：逐行核对点位、采样时刻、单位和填报来源，
          给每份补测出具点位补测核销凭据，供巡检记录关闭原预留待测项。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="supplement-refresh" type="button" @click="reloadAll">
          刷新办理清单
        </button>
      </div>
    </header>

    <p v-if="message" class="status-legend" data-testid="supplement-message">{{ message }}</p>
    <p v-if="errorMessage" class="error-text" data-testid="supplement-error">{{ errorMessage }}</p>

    <!-- 1. 导入离线补测表 -->
    <article class="panel">
      <h3>一、导入离线补测表</h3>
      <form class="filter-bar" @submit.prevent="submitImport">
        <label class="filter-item">
          <span>离线表编号</span>
          <input v-model="form.sheetNo" data-testid="sheet-no" placeholder="如 OFF-20261129-01" />
        </label>
        <label class="filter-item">
          <span>导入人</span>
          <input v-model="form.operator" data-testid="sheet-operator" placeholder="值班员" />
        </label>
        <button class="btn primary" data-testid="import-submit" type="submit" :disabled="busy">
          {{ busy ? '导入中…' : '导入补测表' }}
        </button>
      </form>
      <p class="hint">
        每行字段：点位、采样时刻、读数、单位、填报来源（离线补测表 / 现场监测 / 人工复测）。
        同一张表重传不会新增读数。
      </p>
      <textarea
        v-model="form.rowsText"
        class="rows-input"
        data-testid="sheet-rows"
        rows="5"
        placeholder='[{"点位":"西山-3#掘进工作面","采样时刻":"2026-11-26 09:20","读数":"1.15","单位":"%","填报来源":"离线补测表"}]'
      />
    </article>

    <!-- 2. 未通过归属核对的行 -->
    <article class="panel">
      <h3>二、待补正补测行</h3>
      <table class="data-table">
        <thead>
          <tr><th>批次</th><th>行号</th><th>点位</th><th>采样时刻</th><th>读数</th><th>单位</th><th>填报来源</th><th>未通过原因</th><th>补正</th></tr>
        </thead>
        <tbody>
          <tr v-for="row in rejectedRows" :key="String(row.id)" :data-testid="`rejected-${row.id}`">
            <td>{{ row.batchNo }}</td>
            <td>{{ row.行号 }}</td>
            <td><input v-model="row.point" :data-testid="`fix-point-${row.id}`" /></td>
            <td><input v-model="row.sampledAt" :data-testid="`fix-time-${row.id}`" /></td>
            <td><input v-model="row.value" :data-testid="`fix-value-${row.id}`" /></td>
            <td><input v-model="row.unit" :data-testid="`fix-unit-${row.id}`" /></td>
            <td><input v-model="row.source" :data-testid="`fix-source-${row.id}`" /></td>
            <td class="error-text">{{ row.归属说明 }}</td>
            <td>
              <button class="link" :data-testid="`fix-submit-${row.id}`" type="button" @click="submitCorrection(row)">
                补正重入
              </button>
            </td>
          </tr>
          <tr v-if="!rejectedRows.length">
            <td colspan="9" class="empty-state">当前没有待补正的补测行</td>
          </tr>
        </tbody>
      </table>
    </article>

    <!-- 3. 核销凭据与待测项 -->
    <article class="panel">
      <h3>三、点位补测核销凭据</h3>
      <table class="data-table">
        <thead>
          <tr><th>凭据编号</th><th>点位</th><th>采样时刻</th><th>读数</th><th>填报来源</th><th>结论</th><th>核销状态</th><th>复查资格</th></tr>
        </thead>
        <tbody>
          <tr v-for="voucher in vouchers" :key="String(voucher.凭据编号)" :data-testid="`voucher-${voucher.凭据编号}`">
            <td>{{ voucher.凭据编号 }}</td>
            <td>{{ voucher.点位 }}</td>
            <td>{{ voucher.采样时刻 }}</td>
            <td>{{ voucher.读数 }}{{ voucher.单位 }}</td>
            <td>{{ voucher.填报来源 }}</td>
            <td>{{ voucher.结论 }}</td>
            <td>{{ voucher.状态 }}</td>
            <td>{{ voucher.复查办理资格 ? '有' : '—' }}</td>
          </tr>
          <tr v-if="!vouchers.length">
            <td colspan="8" class="empty-state">还没有出具核销凭据，请先导入补测表</td>
          </tr>
        </tbody>
      </table>
    </article>

    <article class="panel">
      <h3>四、巡检记录核销原待测项</h3>
      <table class="data-table">
        <thead>
          <tr><th>巡检记录</th><th>检查点位</th><th>待测项目</th><th>待测采样时刻</th><th>状态</th><th>核销凭据</th></tr>
        </thead>
        <tbody>
          <tr v-for="log in pendingLogs" :key="String(log.id)" :data-testid="`pending-log-${log.id}`">
            <td>{{ log.id }}</td>
            <td>{{ log.检查点位 }}</td>
            <td>{{ log.待测项目 }}</td>
            <td>{{ log.待测采样时刻 }}</td>
            <td>{{ log.待测状态 }}</td>
            <td class="row-actions">
              <select v-model="log.voucherNo" :data-testid="`log-voucher-${log.id}`">
                <option value="">选择核销凭据</option>
                <option v-for="voucher in vouchersFor(log)" :key="voucher.凭据编号" :value="voucher.凭据编号">
                  {{ voucher.凭据编号 }}（{{ voucher.读数 }}{{ voucher.单位 }}·{{ voucher.填报来源 }}）
                </option>
              </select>
              <button class="link" :data-testid="`log-close-${log.id}`" type="button" @click="closeLog(log)">
                核销
              </button>
            </td>
          </tr>
          <tr v-if="!pendingLogs.length">
            <td colspan="6" class="empty-state">没有仍待核销的巡检记录</td>
          </tr>
        </tbody>
      </table>
    </article>

    <!-- 4. 迟到读数 -->
    <article class="panel">
      <h3>五、迟到读数核对</h3>
      <form class="filter-bar" @submit.prevent="submitLate">
        <label class="filter-item"><span>点位</span><input v-model="late.point" data-testid="late-point" /></label>
        <label class="filter-item"><span>采样时刻</span><input v-model="late.sampledAt" data-testid="late-time" /></label>
        <label class="filter-item"><span>读数</span><input v-model="late.value" data-testid="late-value" /></label>
        <label class="filter-item"><span>单位</span><input v-model="late.unit" data-testid="late-unit" /></label>
        <label class="filter-item"><span>填报来源</span><input v-model="late.source" data-testid="late-source" /></label>
        <button class="btn" data-testid="late-submit" type="submit" :disabled="busy">送入核对</button>
      </form>
    </article>

    <!-- 5. 复查 -->
    <article class="panel">
      <h3>六、超限结论转隐患整改（班组按点位下达）</h3>
      <table class="data-table">
        <thead>
          <tr><th>隐患单</th><th>下达位置</th><th>下达班组</th><th>风险等级</th><th>来源凭据</th><th>状态</th><th>下达</th></tr>
        </thead>
        <tbody>
          <tr v-for="hazard in syncedHazards" :key="String(hazard.id)" :data-testid="`hazard-${hazard.id}`">
            <td>{{ hazard.id }}</td>
            <td>{{ hazard.下达位置 }}</td>
            <td>{{ hazard.下达班组 }}</td>
            <td>{{ hazard.风险等级 }}</td>
            <td>{{ hazard.来源凭据编号 }}</td>
            <td>{{ hazard.status }}</td>
            <td>
              <button
                class="link"
                :data-testid="`hazard-issue-${hazard.id}`"
                type="button"
                :disabled="hazard.status === '已确认'"
                @click="issueHazard(hazard)"
              >
                从本点位下达
              </button>
            </td>
          </tr>
          <tr v-if="!syncedHazards.length">
            <td colspan="7" class="empty-state">暂无由补测核销同步的超限隐患</td>
          </tr>
        </tbody>
      </table>
    </article>

    <article class="panel">
      <h3>七、冲突复查</h3>
      <table class="data-table">
        <thead>
          <tr><th>案件编号</th><th>巡检记录</th><th>点位</th><th>采样时刻</th><th>冲突读数</th><th>状态</th><th>办结</th></tr>
        </thead>
        <tbody>
          <tr v-for="item in reviews" :key="String(item.案件编号)" :data-testid="`review-${item.案件编号}`">
            <td>{{ item.案件编号 }}</td>
            <td>{{ item.巡检记录id }}</td>
            <td>{{ item.点位 }}</td>
            <td>{{ item.采样时刻 }}</td>
            <td>
              <span v-for="reading in item.读数" :key="String(reading.id)" class="legend-item">
                {{ reading.瓦斯浓度 }}（{{ reading.填报来源 }}）
              </span>
            </td>
            <td>{{ item.状态 }}</td>
            <td class="row-actions">
              <select v-model="item.adoptedId" :data-testid="`review-adopt-${item.案件编号}`">
                <option value="">采用读数</option>
                <option v-for="reading in item.读数" :key="String(reading.id)" :value="reading.id">
                  {{ reading.瓦斯浓度 }}·{{ reading.填报来源 }}
                </option>
              </select>
              <button class="link" :data-testid="`review-close-${item.案件编号}`" type="button" @click="closeReviewCase(item)">
                办结复查
              </button>
            </td>
          </tr>
          <tr v-if="!reviews.length">
            <td colspan="7" class="empty-state">没有冲突复查案件</td>
          </tr>
        </tbody>
      </table>
    </article>

    <footer class="page-foot">
      <span>批次 {{ batches.length }} 个 · 凭据 {{ vouchers.length }} 张 · 待补正 {{ rejectedRows.length }} 行</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { listEntries, supplementService } from '@/api/backend-service'

type AnyRow = Record<string, any>

const message = ref('')
const errorMessage = ref('')
const busy = ref(false)
const batches = ref<AnyRow[]>([])
const vouchers = ref<AnyRow[]>([])
const pendingLogs = ref<AnyRow[]>([])
const reviews = ref<AnyRow[]>([])
const syncedHazards = ref<AnyRow[]>([])

const form = ref({
  sheetNo: '',
  operator: '值班员',
  rowsText: '',
})
const late = ref({ point: '', sampledAt: '', value: '', unit: '%', source: '现场监测' })

const rejectedRows = computed(() => {
  const rows: AnyRow[] = []
  for (const batch of batches.value) {
    for (const row of batch.待补正行 || []) {
      rows.push({
        ...row,
        batchNo: batch.批次编号,
        point: row.点位 || '',
        sampledAt: row.采样时刻 || '',
        value: row.读数 || '',
        unit: row.单位 || '%',
        source: row.填报来源 || '离线补测表',
      })
    }
  }
  return rows
})

function vouchersFor(log: AnyRow) {
  return vouchers.value.filter(
    (voucher) =>
      voucher.点位 === log.检查点位 &&
      voucher.采样时刻 === log.待测采样时刻 &&
      voucher.状态 === '有效',
  )
}

function report(payload: AnyRow) {
  if (payload.ok === false) {
    errorMessage.value = payload.message || '办理未完成'
    return
  }
  message.value = payload.message || '办理完成'
}

async function reloadAll() {
  errorMessage.value = ''
  try {
    const [batchPayload, voucherPayload, logPayload, reviewPayload, hazardPayload] = await Promise.all([
      supplementService.batches() as Promise<AnyRow>,
      supplementService.vouchers() as Promise<AnyRow>,
      supplementService.pendingLogs() as Promise<AnyRow>,
      supplementService.reviews() as Promise<AnyRow>,
      listEntries('hazard_rectify', {}) as Promise<{ items: AnyRow[] }>,
    ])
    batches.value = batchPayload.items || []
    vouchers.value = voucherPayload.items || []
    pendingLogs.value = (logPayload.items || []).map((log: AnyRow) => ({ ...log, voucherNo: '' }))
    reviews.value = (reviewPayload.items || []).map((item: AnyRow) => ({ ...item, adoptedId: '' }))
    syncedHazards.value = (hazardPayload.items || []).filter((item) => item.来源凭据编号)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '办理清单读取失败'
  }
}

async function submitImport() {
  busy.value = true
  errorMessage.value = ''
  message.value = ''
  try {
    let rows: AnyRow[]
    try {
      rows = JSON.parse(form.value.rowsText || '[]')
    } catch {
      throw new Error('补测行 JSON 格式不正确')
    }
    if (!Array.isArray(rows) || !rows.length) throw new Error('请填写至少一行补测数据')
    const payload = await supplementService.importTable({
      离线表编号: form.value.sheetNo,
      导入人: form.value.operator,
      行: rows,
    }) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导入失败'
  } finally {
    busy.value = false
  }
}

async function submitCorrection(row: AnyRow) {
  errorMessage.value = ''
  try {
    const payload = await supplementService.correctRow(row.id, {
      点位: row.point,
      采样时刻: row.sampledAt,
      读数: row.value,
      单位: row.unit,
      填报来源: row.source,
    }) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '补正失败'
  }
}

async function closeLog(log: AnyRow) {
  errorMessage.value = ''
  if (!log.voucherNo) {
    errorMessage.value = '请先选择点位补测核销凭据'
    return
  }
  try {
    const payload = await supplementService.closeLog(Number(log.id), log.voucherNo) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '核销失败'
  }
}

async function submitLate() {
  errorMessage.value = ''
  try {
    const payload = await supplementService.lateReading({
      点位: late.value.point,
      采样时刻: late.value.sampledAt,
      读数: late.value.value,
      单位: late.value.unit,
      填报来源: late.value.source,
    }) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '迟到读数核对失败'
  }
}

async function issueHazard(hazard: AnyRow) {
  errorMessage.value = ''
  try {
    const payload = await supplementService.issueHazard(
      Number(hazard.id),
      String(hazard.下达班组 || ''),
    ) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '整改下达失败'
  }
}

async function closeReviewCase(item: AnyRow) {
  errorMessage.value = ''
  if (!item.adoptedId) {
    errorMessage.value = '请先选择采用的读数'
    return
  }
  try {
    const payload = await supplementService.closeReview(
      Number(item.id),
      Number(item.adoptedId),
      '复查采用该读数作为最终结论',
    ) as AnyRow
    report(payload)
    await reloadAll()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '复查办结失败'
  }
}

onMounted(reloadAll)
</script>
