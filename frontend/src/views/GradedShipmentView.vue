<template>
  <section class="page" data-module="graded_shipment" data-testid="graded-shipment-view">
    <header class="page-head">
      <div>
        <h2>分级装运</h2>
        <p class="page-desc">
          按收购合同的分级约定，用质检报告校验「实际等级 × 合同上限 × 累计已签数量」并生成装运放行号；
          降级复核只影响未装走部分，收购方凭放行号签收，各等级重量各自核销。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="gs-create-release" type="button" @click="openRelease">
          生成装运放行号
        </button>
        <button class="btn" data-testid="gs-register-batch" type="button" @click="openBatch">登记仓库批次</button>
        <button class="btn" data-testid="gs-refresh" type="button" :disabled="loading" @click="reloadAll">刷新数据</button>
        <button class="btn ghost" data-testid="gs-reset" type="button" :disabled="busy" @click="resetScenario">
          重置 S12/Q4 演示
        </button>
      </div>
    </header>

    <p v-if="banner" class="gs-banner" :class="banner.kind" role="status" data-testid="gs-banner">
      <span>{{ banner.text }}</span>
      <button class="link" type="button" aria-label="关闭提示" @click="banner = null">×</button>
    </p>

    <div class="stat-row">
      <article v-for="row in ledgerRows" :key="`stat-${row.等级}`" class="stat-card">
        <span class="stat-label">合同 {{ selectedContract }} · {{ row.等级 }}承诺余额</span>
        <strong class="stat-value" :data-testid="`stat-balance-${row.等级}`">{{ fmtKg(row.余额kg) }} kg</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">待处置降级复核</span>
        <strong class="stat-value" data-testid="stat-pending-reviews">{{ pendingReviews.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">合同待办</span>
        <strong class="stat-value" data-testid="stat-todos">{{ conf?.todos.length ?? 0 }}</strong>
      </article>
    </div>

    <!-- ===================== 合同确认页 ===================== -->
    <div class="gs-panel" :data-testid="`contract-confirmation-${selectedContract}`">
      <div class="gs-panel-head">
        <h3>合同确认页 · {{ selectedContract }}</h3>
        <div class="gs-picker" role="tablist" aria-label="选择合同">
          <button
            v-for="item in snapshot?.contracts ?? []"
            :key="item.contract.合同编号"
            class="btn gs-pick"
            :class="{ primary: item.contract.合同编号 === selectedContract }"
            type="button"
            :data-testid="`contract-picker-${item.contract.合同编号}`"
            @click="selectContract(item.contract.合同编号)"
          >
            {{ item.contract.合同编号 }} · {{ item.contract.收购商 }}
          </button>
        </div>
      </div>

      <p v-if="conf" class="gs-sub">
        {{ conf.contract.品种 }} · 签订 {{ conf.contract.签订日期 }} · 交付期限 {{ conf.contract.交付期限 }}
        <span class="gs-muted">｜分级重量各自核销，二级不能顶替一级承诺</span>
      </p>

      <div class="table-scroll">
        <table class="data-table" data-testid="contract-ledger-table">
          <thead>
            <tr>
              <th>约定等级</th><th>合同上限(kg)</th><th>累计已签核销(kg)</th>
              <th>放行指令在途(kg)</th><th>承诺余额(kg)</th><th>还可继续放行(kg)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in ledgerRows" :key="row.等级" :data-testid="`ledger-row-${row.等级}`">
              <td><span class="badge" :class="`grade-${row.等级}`">{{ row.等级 }}</span></td>
              <td>{{ fmtKg(row.合同上限kg) }}</td>
              <td data-testid="`ledger-signed-${row.等级}`">{{ fmtKg(row.累计已签kg) }}</td>
              <td>{{ fmtKg(row.指令在途kg) }}</td>
              <td><strong data-testid="`ledger-balance-${row.等级}`">{{ fmtKg(row.余额kg) }}</strong></td>
              <td><strong data-testid="`ledger-can-load-${row.等级}`">{{ fmtKg(row.可继续放行kg) }}</strong></td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="primaryCanLoad > 0" class="gs-capacity" data-testid="can-load-strip">
        <strong>仓库可继续装 {{ primaryGrade }} {{ fmtKg(primaryCanLoad) }} kg。</strong>
        <span>合同 {{ selectedContract }} 的{{ primaryGrade }}承诺在已核销与在途指令之外仍有额度；
          备用一级批次 Q6（500kg，质检 QC-Q6-20261202）可继续配装。降级部分不占用{{ primaryGrade }}额度。</span>
      </div>

      <!-- 同一笔降级 200kg 接着如何签 -->
      <div v-for="rv in pendingReviews" :key="rv.复核编号" class="gs-review-card"
           :data-testid="`review-card-${rv.复核编号}`">
        <div class="gs-review-flow">
          <div class="gs-flow-node">
            <span class="gs-flow-label">原装运指令（签收端已收到）</span>
            <strong>{{ rv.放行号 }} · {{ rv.原等级 }} {{ fmtKg(rv.对象重量kg) }}kg</strong>
            <small>批次 {{ rv.批次 }} · 原质检等级</small>
          </div>
          <div class="gs-flow-arrow">→ 降级复核 →</div>
          <div class="gs-flow-node gs-flow-downgrade">
            <span class="gs-flow-label">检测方复核结论（尚未上车）</span>
            <strong>{{ rv.复核编号 }} · {{ rv.复核等级 }} {{ fmtKg(rv.对象重量kg) }}kg</strong>
            <small>{{ rv.检测方 }} · {{ rv.复核时间 }} · {{ rv.降级原因 }}</small>
          </div>
        </div>
        <p class="gs-review-hint">
          同一笔 <strong>{{ fmtKg(rv.对象重量kg) }}kg</strong> 有两种下一步，处置后合同确认页与收购方签收端同步更新：
        </p>
        <div class="page-actions">
          <button class="btn primary" type="button"
                  :data-testid="`resolve-accept-${rv.复核编号}`" :disabled="busy"
                  @click="acceptReview(rv)">
            按{{ rv.复核等级 }}额度接收（生成新放行号交收购方签收）
          </button>
          <button class="btn" type="button"
                  :data-testid="`resolve-return-${rv.复核编号}`" :disabled="busy"
                  @click="returnReview(rv)">
            退回待重新配货（仓库配货员办理）
          </button>
        </div>
        <p class="gs-next-owner">下一步承办：<strong>仓库主管</strong> 选择处置方式；接收后由 <strong>收购方签收端</strong> 凭新放行号签收，退回后由 <strong>仓库配货员</strong> 办理重新配货。</p>
      </div>

      <!-- 接收后待签收的新放行号 -->
      <div v-for="rel in acceptedPendingReleases" :key="rel.放行号" class="gs-sign-card"
           :data-testid="`sign-card-${rel.放行号}`">
        <div>
          <strong>降级转级放行：{{ rel.放行号 }}</strong>
          <span class="badge" :class="`grade-${rel.等级}`">{{ rel.等级 }}</span>
          批次 {{ rel.批次 }} · {{ fmtKg(rel.重量kg) }}kg · 来源复核 {{ rel.来源复核号 }}
        </div>
        <button class="btn primary" type="button" :data-testid="`sign-new-${rel.放行号}`"
                @click="openSign(rel)">用放行号 {{ rel.放行号 }} 签收</button>
      </div>

      <!-- 退回后的配货任务 -->
      <div v-for="task in openReallocs" :key="task.任务号" class="gs-task-card"
           :data-testid="`realloc-card-${task.任务号}`">
        <div>
          <strong>重新配货任务 {{ task.任务号 }}</strong>
          批次 {{ task.批次 }} · {{ fmtKg(task.重量kg) }}kg · 承办：{{ task.承办 }} · 状态：{{ task.status }}
        </div>
        <button class="btn" type="button" :data-testid="`complete-realloc-${task.任务号}`"
                :disabled="busy" @click="completeTask(task)">办结配货任务</button>
      </div>

      <div class="gs-grid-2">
        <!-- 档内分开保留：原签收（历史等级事实） -->
        <div class="gs-subpanel" data-testid="original-signoffs-panel">
          <h4>原签收记录（按签收当时实际等级留档）</h4>
          <div class="table-scroll">
            <table class="data-table compact">
              <thead>
                <tr><th>回执编号</th><th>放行号</th><th>等级</th><th>重量(kg)</th><th>签收/上传</th></tr>
              </thead>
              <tbody>
                <tr v-for="s in conf?.original_signoffs ?? []" :key="s.回执编号"
                    :data-testid="`original-signoff-${s.回执编号}`">
                  <td>{{ s.回执编号 }}</td>
                  <td>{{ s.放行号 }}</td>
                  <td><span class="badge" :class="`grade-${s.当时实际等级}`">{{ s.当时实际等级 }}</span></td>
                  <td>{{ fmtKg(s.重量kg) }}</td>
                  <td class="gs-time">{{ s.签收时间 }}<br />上传 {{ s.上传时间 }}</td>
                </tr>
                <tr v-if="!(conf?.original_signoffs ?? []).length">
                  <td colspan="5" class="empty-state">暂无已核销签收</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- 待处理差额 -->
        <div class="gs-subpanel" data-testid="pending-differences">
          <h4>待处理差额（同一笔 200kg 的分歧与迟到回执）</h4>
          <ul v-if="(conf?.pending_differences ?? []).length" class="gs-diff-list">
            <li v-for="(d, i) in conf?.pending_differences" :key="`diff-${i}`" :data-testid="`pending-diff-${i}`">
              <div><span class="gs-diff-type">{{ d.类型 }}</span> {{ d.复核编号 ?? d.差额号 ?? d.回执编号 }}</div>
              <p>批次 {{ d.批次 }} · {{ fmtKg(d.重量kg) }}kg ·
                <span v-if="d.原等级">{{ d.原等级 }} → {{ d.复核等级 }}</span>
                <span v-else>申报 {{ d.申报等级 }}</span>
              </p>
              <p class="gs-muted">下一步：{{ d.下一步承办 }} —— {{ d.下一步动作 }}</p>
            </li>
          </ul>
          <p v-else class="empty-state" data-testid="no-pending-diff">无未结差额，降级与签收事实已对齐。</p>
        </div>
      </div>

      <h4>合同待办（放行结论同步给收购方/仓库）</h4>
      <ul class="gs-todo-list" data-testid="contract-todos">
        <li v-for="todo in conf?.todos ?? []" :key="todo.todo_id" class="gs-todo" :data-testid="`todo-${todo.todo_id}`">
          <span class="badge todo-badge">{{ todo.类型 }}</span>
          <span class="gs-todo-content">{{ todo.内容 }}</span>
          <span class="gs-owner">{{ todo.承办 }} · {{ todo.状态 }}</span>
        </li>
        <li v-if="!(conf?.todos ?? []).length" class="empty-state">合同暂无待办</li>
      </ul>
    </div>

    <!-- ===================== 批次两类事实 ===================== -->
    <div class="gs-panel">
      <div class="gs-panel-head">
        <h3>批次事实：预计装运与已装运分开保留</h3>
        <div class="gs-picker" role="tablist" aria-label="选择批次">
          <button v-for="b in snapshot?.batches ?? []" :key="b.批次" class="btn gs-pick"
                  :class="{ primary: b.批次 === selectedBatch }" type="button"
                  :data-testid="`batch-picker-${b.批次}`"
                  @click="selectBatch(b.批次)">
            {{ b.批次 }} · {{ b.实际等级 }} {{ fmtKg(b.批次重量kg) }}kg
          </button>
        </div>
      </div>

      <div v-if="facts" :data-testid="`batch-facts-${facts.batch.批次}`">
        <p class="gs-sub">
          库位 {{ facts.batch.库位 }} · 质检报告 {{ facts.batch.质检报告 }} ·
          已装运 {{ fmtKg(facts.batch.已装运重量kg) }}kg / 未装 {{ fmtKg(facts.batch.未装重量kg) }}kg
        </p>
        <div class="gs-grid-2">
          <div class="gs-subpanel">
            <h4>预计装运事实（放行指令，含已改级转出的原指令）</h4>
            <div class="table-scroll">
              <table class="data-table compact">
                <thead><tr><th>放行号</th><th>合同</th><th>指令等级</th><th>重量</th><th>状态</th><th>下发时间</th></tr></thead>
                <tbody>
                  <tr v-for="f in facts.planned_shipments" :key="`p-${f.放行号}-${f.指令等级}`">
                    <td>{{ f.放行号 }}</td><td>{{ f.合同编号 }}</td>
                    <td><span class="badge" :class="`grade-${f.指令等级}`">{{ f.指令等级 }}</span></td>
                    <td>{{ fmtKg(f.重量kg) }}kg</td><td>{{ f.状态 }}</td><td>{{ f.指令下发时间 }}</td>
                  </tr>
                  <tr v-if="!facts.planned_shipments.length"><td colspan="6" class="empty-state">无预计装运指令</td></tr>
                </tbody>
              </table>
            </div>
          </div>
          <div class="gs-subpanel">
            <h4>已装运事实（回执按当时实际等级显示）</h4>
            <div class="table-scroll">
              <table class="data-table compact">
                <thead><tr><th>回执编号</th><th>放行号</th><th>当时等级</th><th>重量</th><th>签收时间</th><th>上传时间</th></tr></thead>
                <tbody>
                  <tr v-for="f in facts.shipped_shipments" :key="`s-${f.回执编号}`">
                    <td>{{ f.回执编号 }}</td><td>{{ f.放行号 }}</td>
                    <td><span class="badge" :class="`grade-${f.当时实际等级}`">{{ f.当时实际等级 }}</span></td>
                    <td>{{ fmtKg(f.重量kg) }}kg</td><td>{{ f.签收时间 }}</td><td>{{ f.上传时间 }}</td>
                  </tr>
                  <tr v-if="!facts.shipped_shipments.length"><td colspan="6" class="empty-state">尚无已装运回执</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
        <h4>同批次降级复核记录</h4>
        <ul class="gs-diff-list">
          <li v-for="rv in facts.reviews" :key="`fact-rv-${rv.复核编号}`">
            <div><strong>{{ rv.复核编号 }}</strong> · {{ rv.原等级 }} → {{ rv.复核等级 }} · {{ fmtKg(rv.对象重量kg) }}kg · {{ rv.status }}</div>
            <p class="gs-muted">复核时点保留预计装运 {{ rv.预计装运事实?.length ?? 0 }} 条、已装运 {{ rv.已装运事实?.length ?? 0 }} 条事实快照；{{ rv.降级原因 }}</p>
          </li>
          <li v-if="!facts.reviews.length" class="empty-state">该批次暂无降级复核</li>
        </ul>
      </div>
    </div>

    <!-- ===================== 放行单台账 ===================== -->
    <div class="gs-panel">
      <h3>装运放行单（销售合同凭放行号签收）</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>装运放行号</th><th>合同</th><th>批次</th><th>质检报告</th><th>等级</th>
              <th>指令重量(kg)</th><th>已核销(kg)</th><th>待签(kg)</th><th>状态</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in snapshot?.releases ?? []" :key="r.id" :data-testid="`release-row-${r.放行号}`">
              <td><strong>{{ r.放行号 }}</strong></td>
              <td>{{ r.合同编号 }}</td>
              <td>{{ r.批次 }}</td>
              <td>{{ r.质检报告 || '—' }}</td>
              <td><span class="badge" :class="`grade-${r.等级}`">{{ r.等级 }}</span></td>
              <td>{{ fmtKg(r.重量kg) }}</td>
              <td>{{ fmtKg(r.已核销重量kg) }}</td>
              <td>{{ fmtKg(r.待签重量kg) }}</td>
              <td><span class="gs-status" :class="`st-${r.status}`">{{ r.status }}</span></td>
              <td class="row-actions">
                <button class="link" type="button" :data-testid="`row-sign-${r.放行号}`" @click="openSign(r)">用放行号签收</button>
                <button class="link" type="button" :data-testid="`row-review-${r.放行号}`" @click="openReview(r)">提交降级复核</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <footer class="page-foot">
      <span>分级装运数据来自后端事务存储，重复回执号幂等不重复核销</span>
      <span v-if="loading" class="gs-muted">加载中…</span>
    </footer>

    <!-- ===================== 生成放行号弹窗 ===================== -->
    <div v-if="modal === 'release'" class="modal-backdrop" data-testid="modal-release">
      <form class="modal" @submit.prevent="submitRelease">
        <h3>用质检报告校验合同分级 · 生成装运放行号</h3>
        <label class="create-field"><span>合同编号</span>
          <select v-model="releaseForm.contract_no" data-testid="release-contract">
            <option v-for="c in snapshot?.contracts ?? []" :key="c.contract.合同编号" :value="c.contract.合同编号">
              {{ c.contract.合同编号 }}（{{ c.contract.收购商 }}）
            </option>
          </select>
        </label>
        <label class="create-field"><span>仓库批次</span>
          <select v-model="releaseForm.batch_no" data-testid="release-batch">
            <option v-for="b in snapshot?.batches ?? []" :key="b.批次" :value="b.批次">
              {{ b.批次 }} · 实际{{ b.实际等级 }} {{ fmtKg(b.批次重量kg) }}kg
            </option>
          </select>
        </label>
        <label class="create-field"><span>质检报告编号（可留空，等级以报告为准）</span>
          <input v-model="releaseForm.qc_report_no" list="qc-report-list" data-testid="release-qc" placeholder="QC-Q4-20261204" />
        </label>
        <datalist id="qc-report-list">
          <option v-for="q in qcOptions" :key="q.id" :value="q.报告编号" />
        </datalist>
        <label class="create-field"><span>放行等级（与质检/合同额度一致，可留空取报告等级）</span>
          <select v-model="releaseForm.grade" data-testid="release-grade">
            <option value="">按质检报告判定</option>
            <option value="一级">一级</option><option value="二级">二级</option><option value="三级">三级</option>
          </select>
        </label>
        <label class="create-field"><span>放行重量（kg）</span>
          <input v-model="releaseForm.weight_kg" type="number" min="0" step="0.1" required data-testid="release-weight" />
        </label>
        <label class="create-field"><span>经办人</span>
          <input v-model="releaseForm.operator" data-testid="release-operator" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="modal = null">取消</button>
          <button class="btn primary" type="submit" data-testid="submit-release" :disabled="busy">
            {{ busy ? '提交中…' : '校验并生成放行号' }}
          </button>
        </div>
      </form>
    </div>

    <!-- ===================== 降级复核弹窗 ===================== -->
    <div v-if="modal === 'review'" class="modal-backdrop" data-testid="modal-review">
      <form class="modal" @submit.prevent="submitReview">
        <h3>提交降级复核（仅影响尚未装走部分）</h3>
        <label class="create-field"><span>批次</span>
          <input v-model="reviewForm.batch_no" required data-testid="review-batch" />
        </label>
        <label class="create-field"><span>原装运放行号</span>
          <input v-model="reviewForm.release_no" data-testid="review-release" />
        </label>
        <label class="create-field"><span>复核重量（kg，默认该放行单未装余量）</span>
          <input v-model="reviewForm.weight_kg" type="number" min="0" step="0.1" required data-testid="review-weight" />
        </label>
        <label class="create-field"><span>复核后等级</span>
          <select v-model="reviewForm.review_grade" data-testid="review-grade">
            <option value="一级">一级</option><option value="二级">二级</option><option value="三级">三级</option>
          </select>
        </label>
        <label class="create-field"><span>复核质检报告编号</span>
          <input v-model="reviewForm.qc_report_no" list="qc-report-list" data-testid="review-qc" />
        </label>
        <label class="create-field"><span>检测方</span>
          <input v-model="reviewForm.reviewer" data-testid="review-reviewer" />
        </label>
        <label class="create-field"><span>降级原因</span>
          <textarea v-model="reviewForm.reason" rows="3" data-testid="review-reason"></textarea>
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="modal = null">取消</button>
          <button class="btn primary" type="submit" data-testid="submit-review" :disabled="busy">提交降级复核</button>
        </div>
      </form>
    </div>

    <!-- ===================== 签收回执弹窗 ===================== -->
    <div v-if="modal === 'sign'" class="modal-backdrop" data-testid="modal-sign">
      <form class="modal" @submit.prevent="submitSign">
        <h3>凭装运放行号签收（销售合同签收）</h3>
        <p class="gs-sub">回执编号相同的重复提交不会再次核销；装车口回执可在回办公网后补传上传时间。</p>
        <label class="create-field"><span>装运放行号</span>
          <input v-model="signForm.release_no" required data-testid="sign-release-no" />
        </label>
        <label class="create-field"><span>回执编号（幂等键，留空由系统生成）</span>
          <input v-model="signForm.receipt_no" data-testid="sign-receipt-no" placeholder="HZ-Q4-20261205-02" />
        </label>
        <label class="create-field"><span>签收重量（kg）</span>
          <input v-model="signForm.weight_kg" type="number" min="0" step="0.1" required data-testid="sign-weight" />
        </label>
        <label class="create-field"><span>签收人</span>
          <input v-model="signForm.signer" data-testid="sign-signer" />
        </label>
        <label class="create-field"><span>签收时间</span>
          <input v-model="signForm.signed_at" type="datetime-local" data-testid="sign-signed-at" />
        </label>
        <label class="create-field"><span>回执上传时间（可晚于签收时间）</span>
          <input v-model="signForm.uploaded_at" type="datetime-local" data-testid="sign-uploaded-at" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="modal = null">取消</button>
          <button class="btn primary" type="submit" data-testid="submit-sign" :disabled="busy">提交签收回执</button>
        </div>
      </form>
    </div>

    <!-- ===================== 登记批次弹窗 ===================== -->
    <div v-if="modal === 'batch'" class="modal-backdrop" data-testid="modal-batch">
      <form class="modal" @submit.prevent="submitBatch">
        <h3>登记仓库批次</h3>
        <label class="create-field"><span>批次号</span>
          <input v-model="batchForm.batch_no" required data-testid="batch-no" placeholder="Q10" />
        </label>
        <label class="create-field"><span>品种</span>
          <input v-model="batchForm.品种" data-testid="batch-product" />
        </label>
        <label class="create-field"><span>实际等级</span>
          <select v-model="batchForm.实际等级" data-testid="batch-grade">
            <option value="一级">一级</option><option value="二级">二级</option><option value="三级">三级</option>
          </select>
        </label>
        <label class="create-field"><span>批次重量（kg）</span>
          <input v-model="batchForm.批次重量kg" type="number" min="0" step="0.1" required data-testid="batch-weight" />
        </label>
        <label class="create-field"><span>库位</span>
          <input v-model="batchForm.库位" data-testid="batch-location" />
        </label>
        <label class="create-field"><span>质检报告编号</span>
          <input v-model="batchForm.qc_report_no" list="qc-report-list" data-testid="batch-qc" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="modal = null">取消</button>
          <button class="btn primary" type="submit" data-testid="submit-batch" :disabled="busy">登记批次</button>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  gradedApi,
  type ContractConfirmation,
  type GsActionResult,
  type GsRow,
  type GsSnapshot,
  type BatchFacts,
} from '@/api/gradedShipment'

const selectedContract = ref('S12')
const selectedBatch = ref('Q4')
const snapshot = ref<GsSnapshot | null>(null)
const conf = ref<ContractConfirmation | null>(null)
const facts = ref<BatchFacts | null>(null)
const qcOptions = ref<GsRow[]>([])
const loading = ref(false)
const busy = ref(false)
const banner = ref<{ kind: 'ok' | 'error'; text: string } | null>(null)
const modal = ref<null | 'release' | 'review' | 'sign' | 'batch'>(null)

const releaseForm = ref<Record<string, string>>({})
const reviewForm = ref<Record<string, string>>({})
const signForm = ref<Record<string, string>>({})
const batchForm = ref<Record<string, string>>({})

const ledgerRows = computed(() => conf.value?.ledger ?? [])
const pendingReviews = computed(() => (conf.value?.reviews ?? []).filter((r) => r.status === '待处置'))
const acceptedPendingReleases = computed(() =>
  (conf.value?.releases ?? []).filter(
    (r) => r.来源复核号 && Number(r.待签重量kg ?? 0) > 0 && r.status !== '已签收',
  ),
)
const openReallocs = computed(() => (conf.value?.reallocations ?? []).filter((t) => t.status === '待重新配货'))
const primaryGrade = computed(() => (ledgerRows.value[0]?.等级 ?? '一级'))
const primaryCanLoad = computed(() => Number(conf.value?.can_load_kg?.[primaryGrade.value] ?? 0))

function fmtKg(value: unknown): string {
  const n = Number(value ?? 0)
  if (!Number.isFinite(n)) return '0'
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

async function loadQcOptions() {
  try {
    const result = await gradedApi.qualityReports()
    qcOptions.value = result.items ?? []
  } catch {
    qcOptions.value = []
  }
}

async function reloadAll() {
  loading.value = true
  try {
    const [snap, confirmation, batchFacts] = await Promise.all([
      gradedApi.overview(),
      gradedApi.confirmation(selectedContract.value),
      gradedApi.batchFacts(selectedBatch.value),
    ])
    snapshot.value = snap
    conf.value = confirmation
    facts.value = batchFacts
  } catch (error) {
    banner.value = { kind: 'error', text: error instanceof Error ? error.message : '分级装运数据加载失败' }
  } finally {
    loading.value = false
  }
}

function selectContract(no: string) {
  selectedContract.value = no
  void reloadAll()
}

function selectBatch(no: string) {
  selectedBatch.value = no
  void reloadAll()
}

async function runAction(fn: () => Promise<GsActionResult>, reload = true): Promise<GsActionResult | null> {
  busy.value = true
  try {
    const result = await fn()
    banner.value = { kind: result.ok ? 'ok' : 'error', text: result.message }
    if (result.ok && reload) await reloadAll()
    return result
  } catch (error) {
    banner.value = { kind: 'error', text: error instanceof Error ? error.message : '操作失败' }
    return null
  } finally {
    busy.value = false
  }
}

function openRelease() {
  releaseForm.value = {
    contract_no: selectedContract.value,
    batch_no: selectedBatch.value,
    qc_report_no: '',
    grade: '',
    weight_kg: '',
    operator: '仓库主管-吴仓',
    remark: '',
  }
  modal.value = 'release'
}

function openBatch() {
  batchForm.value = {
    batch_no: '',
    品种: '大黄鱼',
    实际等级: '一级',
    批次重量kg: '',
    库位: '冷库待分区',
    qc_report_no: '',
  }
  modal.value = 'batch'
}

function openReview(row?: GsRow) {
  const release = row ?? snapshot.value?.releases.find((r) => r.放行号 === 'RF-S12-Q4-001')
  reviewForm.value = {
    batch_no: String(release?.批次 ?? selectedBatch.value),
    release_no: String(release?.放行号 ?? ''),
    weight_kg: String(release?.待签重量kg ?? 200),
    review_grade: '二级',
    qc_report_no: release?.批次 === 'Q4' ? 'QC-Q4-20261205-RV' : '',
    reviewer: '林敏',
    reason: '',
  }
  modal.value = 'review'
}

function suggestReceiptNo(row?: GsRow): string {
  const batch = row?.批次 ?? 'BATCH'
  const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '') +
    String(Math.floor(Math.random() * 900) + 100)
  return `HZ-${batch}-${stamp}`
}

function openSign(row?: GsRow) {
  signForm.value = {
    release_no: String(row?.放行号 ?? ''),
    receipt_no: suggestReceiptNo(row),
    weight_kg: row && Number(row.待签重量kg) > 0 ? String(row.待签重量kg) : '',
    signer: '',
    signed_at: '',
    uploaded_at: '',
  }
  modal.value = 'sign'
}

async function submitRelease() {
  const body = { ...releaseForm.value, weight_kg: Number(releaseForm.value.weight_kg) }
  const result = await runAction(() => gradedApi.createRelease(body))
  if (result?.ok) modal.value = null
}

async function submitBatch() {
  const body = { ...batchForm.value, 批次重量kg: Number(batchForm.value.批次重量kg) }
  const result = await runAction(() => gradedApi.registerBatch(body))
  if (result?.ok) {
    modal.value = null
    if (result.batch?.批次) selectedBatch.value = result.batch.批次
    await reloadAll()
  }
}

async function submitReview() {
  const body = { ...reviewForm.value, weight_kg: Number(reviewForm.value.weight_kg) }
  const result = await runAction(() => gradedApi.createReview(body))
  if (result?.ok) modal.value = null
}

async function submitSign() {
  const body: Record<string, unknown> = { ...signForm.value, weight_kg: Number(signForm.value.weight_kg) }
  const result = await runAction(() => gradedApi.signReceipt(body))
  if (result?.ok && result.settled !== false) modal.value = null
  if (result?.ok && result.settled === false) modal.value = null
}

async function acceptReview(review: GsRow) {
  const result = await runAction(() => gradedApi.acceptReview(review.复核编号))
  if (result?.ok && result.release) {
    // 处置完成后直接把同一笔货的新放行号签收单打开，明确“接着如何签”。
    openSign({ ...result.release, 待签重量kg: result.release.重量kg })
  }
}

async function returnReview(review: GsRow) {
  await runAction(() => gradedApi.returnReview(review.复核编号))
}

async function completeTask(task: GsRow) {
  await runAction(() => gradedApi.completeReallocation(task.任务号))
}

async function resetScenario() {
  const result = await runAction(() => gradedApi.resetDemo())
  if (result?.ok) {
    selectedContract.value = 'S12'
    selectedBatch.value = 'Q4'
    await reloadAll()
  }
}

onMounted(() => {
  void loadQcOptions()
  void reloadAll()
})
</script>

<style scoped>
.gs-banner { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 10px 14px; border-radius: 8px; font-size: 13px; margin: 10px 0; border: 1px solid var(--border); background: #fff; }
.gs-banner.ok { border-color: #9bc6a6; background: #eef7f0; color: #16502e; }
.gs-banner.error { border-color: #e6a99f; background: #fdf1ef; color: #9b2c1c; }
.gs-banner .link { font-size: 18px; line-height: 1; }
.gs-panel { background: #fff; border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin: 14px 0; }
.gs-panel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.gs-panel h3 { margin: 0 0 6px; font-size: 18px; color: #193e32; }
.gs-panel h4 { margin: 16px 0 8px; font-size: 14px; color: #344e40; }
.gs-sub { font-size: 13px; color: #3f554b; margin: 6px 0 12px; }
.gs-muted { color: var(--muted); }
.gs-picker { display: flex; gap: 6px; flex-wrap: wrap; }
.gs-pick { min-height: 34px; padding: 4px 10px; font-size: 12px; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.badge.grade-一级 { background: #d4edda; color: #155724; }
.badge.grade-二级 { background: #fff3cd; color: #856404; }
.badge.grade-三级 { background: #f8d7da; color: #721c24; }
.badge.grade-特级 { background: #e0e7ff; color: #3730a3; }
.todo-badge { background: #e6ede7; color: #344e40; border-radius: 6px; }
.gs-status { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; background: #eef2f0; color: #3f554b; white-space: nowrap; }
.gs-status.st-部分签收, .gs-status.st-降级复核中 { background: #fff3cd; color: #856404; }
.gs-status.st-已签收 { background: #d4edda; color: #155724; }
.gs-status.st-已转级 { background: #d1e7dd; color: #0f5132; }
.gs-status.st-已退回 { background: #f8d7da; color: #721c24; }
.gs-capacity { margin: 12px 0; padding: 12px 14px; border-radius: 10px; background: #eef7f0; border: 1px dashed #708c70; font-size: 13px; line-height: 1.7; }
.gs-capacity strong { color: #163e32; font-size: 15px; margin-right: 6px; }
.gs-review-card { border: 1px solid #e0b84c; background: #fffdf5; border-radius: 10px; padding: 14px; margin: 14px 0; }
.gs-review-flow { display: flex; align-items: stretch; gap: 10px; flex-wrap: wrap; }
.gs-flow-node { flex: 1; min-width: 220px; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: #fff; display: flex; flex-direction: column; gap: 4px; }
.gs-flow-downgrade { border-color: #e0b84c; background: #fff8e6; }
.gs-flow-label { font-size: 12px; color: var(--muted); }
.gs-flow-arrow { align-self: center; font-size: 13px; font-weight: 700; color: #856404; white-space: nowrap; }
.gs-review-hint { font-size: 13px; margin: 12px 0 8px; }
.gs-next-owner { font-size: 12px; color: var(--muted); margin: 10px 0 0; }
.gs-sign-card, .gs-task-card { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; border: 1px solid #9bc6a6; background: #f3faf5; border-radius: 10px; padding: 12px 14px; margin: 10px 0; font-size: 13px; }
.gs-task-card { border-color: #e6a99f; background: #fdf6f4; }
.gs-grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
.gs-subpanel { border: 1px solid var(--border); border-radius: 10px; padding: 12px; background: #fbfcfa; min-width: 0; }
.data-table.compact th, .data-table.compact td { padding: 7px 8px; font-size: 12px; }
.gs-time { white-space: nowrap; color: var(--muted); font-size: 12px; }
.gs-diff-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.gs-diff-list li { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; background: #fff; font-size: 13px; }
.gs-diff-list p { margin: 4px 0 0; }
.gs-diff-type { display: inline-block; background: #fdeecd; color: #8a5a00; border-radius: 6px; padding: 1px 8px; font-size: 12px; margin-right: 6px; }
.gs-todo-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.gs-todo { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; border: 1px solid var(--border); border-radius: 8px; padding: 9px 12px; background: #fbfcfa; font-size: 13px; }
.gs-todo-content { flex: 1; min-width: 260px; line-height: 1.6; }
.gs-owner { color: var(--muted); font-size: 12px; white-space: nowrap; }
.modal select, .modal textarea { width: 100%; font: inherit; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; }
@media (max-width: 900px) {
  .gs-grid-2 { grid-template-columns: 1fr; }
  .gs-review-flow { flex-direction: column; }
  .gs-flow-arrow { transform: rotate(90deg); align-self: flex-start; }
}
</style>
