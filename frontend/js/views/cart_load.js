import { api } from "../api.js";
const { ref, computed, onMounted, defineComponent } = Vue;

const FIRING_STATE_LABELS = {
  draft: "草稿",
  ready: "待烧",
  firing: "烧成中",
  sealed: "曲线已封",
  finished: "已出窑",
  retired: "停用",
  void: "作废",
};

function firingStateText(state) {
  return FIRING_STATE_LABELS[state] || state;
}

// 停用态必须映成红色阻断；只有已封/已出窑等正向终态才用绿色——
// 这是 kilnfire-11 页假绿防线：retired 绝不映射 tag-ok/可装。
function firingBadgeClass(state) {
  return state === "retired" ? "tag-bad" : state === "sealed" ? "tag-ok" : "muted";
}

export function createCartLoad() {
  return defineComponent({
    name: "CartLoad",
    setup() {
      const carts = ref([]);
      const firings = ref([]);
      const lines = ref([]);
      const locks = ref({ holders: [], traces: [] });
      const cartForm = ref({ code: "", shelf_tiers: 6 });
      const form = ref({ cart_id: null, firing_id: null, sagger_code: "SG-方12", tier: 1, piece_count: 4 });
      const msg = ref("");
      const okMsg = ref("");

      // 装窑口打开窑次档案后，选中态一律以服务端 /api/firings 的状态为准
      const selectedFiring = computed(
        () => firings.value.find((f) => f.id === form.value.firing_id) || null,
      );
      const retiredSelected = computed(
        () => !!selectedFiring.value && selectedFiring.value.state === "retired",
      );
      const selectedCart = computed(
        () => carts.value.find((c) => c.id === form.value.cart_id) || null,
      );

      async function loadCarts() {
        carts.value = (await api("/api/carts")).items || [];
      }
      async function loadFirings() {
        firings.value = (await api("/api/firings")).items || [];
      }
      async function loadLocks() {
        locks.value = await api("/api/locks");
      }
      async function loadLines() {
        if (!form.value.cart_id) {
          lines.value = [];
          return;
        }
        lines.value = (await api(`/api/loading?cart_id=${form.value.cart_id}`)).items || [];
      }
      async function loadAll() {
        await Promise.all([loadCarts(), loadFirings(), loadLocks()]);
        if (form.value.cart_id == null && carts.value.length) {
          form.value.cart_id = carts.value[0].id;
        }
        await loadLines();
      }

      async function createCart() {
        msg.value = "";
        try {
          await api("/api/carts", { method: "POST", body: cartForm.value });
          cartForm.value = { code: "", shelf_tiers: 6 };
          await loadCarts();
        } catch (e) { msg.value = e.message; }
      }
      async function occupy(id) {
        try { await api(`/api/carts/${id}/occupy`, { method: "POST", body: {} }); await loadCarts(); }
        catch (e) { msg.value = e.message; }
      }
      async function release(id) {
        try { await api(`/api/carts/${id}/release`, { method: "POST", body: {} }); await loadCarts(); }
        catch (e) { msg.value = e.message; }
      }
      async function onCartChange() {
        await loadLines();
      }
      function onFiringChange() {
        msg.value = "";
        okMsg.value = "";
      }

      async function addLine() {
        msg.value = "";
        okMsg.value = "";
        // 前端第一道闸：停用选中直接拦下并读停用态；服务端同事务校验才是硬闸
        if (retiredSelected.value) {
          msg.value = "选中窑次已停用，装窑口读取停用态：禁止再写入正式装窑行。";
          return;
        }
        if (form.value.firing_id == null) {
          msg.value = "请先在装窑口选择要绑定的窑次。";
          return;
        }
        try {
          await api("/api/loading", { method: "POST", body: form.value });
          okMsg.value = "正式装窑行已登记";
          await loadLines();
          // 回读窑次态：并发下该窑次可能刚被停用，页面必须立刻反映
          await loadFirings();
        } catch (e) {
          msg.value = e.message;
          await loadFirings();
        }
      }

      onMounted(loadAll);
      return {
        carts, firings, lines, locks, cartForm, form, msg, okMsg,
        selectedFiring, retiredSelected, selectedCart,
        createCart, occupy, release, addLine, onCartChange, onFiringChange,
        refreshLocks: loadLocks, firingStateText, firingBadgeClass,
      };
    },
    template: `
    <div class="panel">
      <h3>窑车装窑 · 装窑口</h3>
      <p class="muted">装窑口打开窑次档案即从服务端读取状态；窑次一旦停用，本页映红色阻断并禁用登记，服务端同事务硬拦截、正式装窑册无新行（kilnfire-11 甲路径，非只置灰皮）。</p>
      <div class="row">
        <div>
          <label>绑定窑次（打开档案读态）</label>
          <select v-model.number="form.firing_id" @change="onFiringChange">
            <option :value="null" disabled>— 选择窑次 —</option>
            <option v-for="f in firings" :key="f.id" :value="f.id">
              {{ f.run_no }} · {{ firingStateText(f.state) }}
            </option>
          </select>
        </div>
        <div>
          <label>窑车</label>
          <select v-model.number="form.cart_id" @change="onCartChange">
            <option v-for="c in carts" :key="c.id" :value="c.id">{{ c.code }}（{{ c.shelf_tiers }} 层 · {{ c.status }}）</option>
          </select>
        </div>
        <div><label>匣钵编号</label><input v-model="form.sagger_code" /></div>
        <div><label>层位</label><input type="number" v-model.number="form.tier" min="1" /></div>
        <div><label>件数</label><input type="number" v-model.number="form.piece_count" min="1" /></div>
        <div><label>&nbsp;</label><button class="primary" :disabled="retiredSelected" @click="addLine">登记装窑行</button></div>
      </div>
      <div v-if="selectedFiring" class="load-state">
        窑次档案 {{ selectedFiring.run_no }} 装窑口读态：
        <span :class="firingBadgeClass(selectedFiring.state)">{{ firingStateText(selectedFiring.state) }}</span>
        <span class="muted" v-if="selectedFiring.state === 'retired' && selectedFiring.retire_reason">｜停用原因：{{ selectedFiring.retire_reason }}</span>
        <span class="muted" v-if="selectedFiring.state === 'retired' && selectedFiring.retired_at">｜停用时间：{{ selectedFiring.retired_at }}</span>
      </div>
      <p class="tag-bad" v-if="retiredSelected">窑次档案已停用，装窑口读取停用态：禁止再写入正式装窑行（提交按钮已禁用；即使绕过页面，服务端同事务拒绝且正式册无新行）。</p>
      <p class="tag-bad" v-if="msg">{{ msg }}</p>
      <p class="tag-ok" v-if="okMsg">{{ okMsg }}</p>
    </div>

    <div class="panel">
      <h3>本窑车正式装窑行<span class="muted" v-if="selectedCart">（{{ selectedCart.code }}）</span></h3>
      <table>
        <thead><tr><th>ID</th><th>绑定窑次</th><th>匣钵</th><th>层</th><th>件</th><th>写入时间</th></tr></thead>
        <tbody>
          <tr v-for="l in lines" :key="l.id">
            <td>{{ l.id }}</td><td>{{ l.firing_id || '—' }}</td><td>{{ l.sagger_code }}</td>
            <td>{{ l.tier }}</td><td>{{ l.piece_count }}</td><td class="muted">{{ l.created_at }}</td>
          </tr>
          <tr v-if="!lines.length"><td colspan="6" class="muted">暂无正式装窑行</td></tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h3>窑车主档</h3>
      <div class="row">
        <div><label>车号</label><input v-model="cartForm.code" /></div>
        <div><label>层数</label><input type="number" v-model.number="cartForm.shelf_tiers" /></div>
        <div><label>&nbsp;</label><button class="primary" @click="createCart">登记窑车</button></div>
      </div>
      <table>
        <thead><tr><th>ID</th><th>车号</th><th>层数</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="it in carts" :key="it.id">
            <td>{{ it.id }}</td><td>{{ it.code }}</td><td>{{ it.shelf_tiers }}</td><td>{{ it.status }}</td>
            <td>
              <button class="ghost" @click="occupy(it.id)">装窑占用</button>
              <button class="ghost" @click="release(it.id)">释放</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h3>争用锁 <button class="ghost" @click="refreshLocks">刷新争用痕</button></h3>
      <p class="muted">「停用装窑互斥」键 <code>f11-retire-load:&lt;窑次ID&gt;</code> 的 won/lost 痕来自停用与装窑的同事务临界区；下表另列通用持锁人与争用痕。</p>
      <table>
        <thead><tr><th>锁键</th><th>持锁人</th><th>代次</th><th>到期时间</th></tr></thead>
        <tbody>
          <tr v-for="h in locks.holders" :key="h.lock_key">
            <td>{{ h.lock_key }}</td><td>{{ h.holder }}</td><td>{{ h.generation }}</td><td class="muted">{{ h.expires_at }}</td>
          </tr>
          <tr v-if="!locks.holders.length"><td colspan="4" class="muted">当前无持锁行</td></tr>
        </tbody>
      </table>
      <table style="margin-top:10px">
        <thead><tr><th>时间</th><th>锁键</th><th>操作者</th><th>结果</th></tr></thead>
        <tbody>
          <tr v-for="t in locks.traces" :key="t.id">
            <td class="muted">{{ t.created_at }}</td><td>{{ t.lock_key }}</td><td>{{ t.actor }}</td>
            <td :class="t.result === 'lost' ? 'tag-bad' : 'tag-ok'">{{ t.result }}</td>
          </tr>
          <tr v-if="!locks.traces.length"><td colspan="4" class="muted">暂无争用痕</td></tr>
        </tbody>
      </table>
    </div>`,
  });
}
