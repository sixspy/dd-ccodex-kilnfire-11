import { api } from "../api.js";
const { ref, computed, onMounted, defineComponent } = Vue;

const FIRING_STATE_LABELS = {
  draft: "草稿", ready: "待烧", firing: "烧成中", sealed: "曲线已封",
  finished: "已出窑", retired: "停用", void: "作废",
};

export function createLoadingDesk() {
  return defineComponent({
    name: "LoadingDesk",
    setup() {
      const items = ref([]);
      const firings = ref([]);
      const form = ref({ cart_id: 1, firing_id: null, sagger_code: "SG-方12", tier: 1, piece_count: 4 });
      const density = ref(null);
      const msg = ref("");

      const selectedFiring = computed(
        () => firings.value.find((f) => f.id === form.value.firing_id) || null,
      );
      const retiredSelected = computed(
        () => !!selectedFiring.value && selectedFiring.value.state === "retired",
      );

      async function load() {
        items.value = (await api("/api/loading")).items || [];
        firings.value = (await api("/api/firings")).items || [];
      }
      async function add() {
        msg.value = "";
        if (retiredSelected.value) {
          msg.value = "所选窑次已停用：装窑口读停用态，禁止再写入正式装窑行。";
          return;
        }
        try {
          await api("/api/loading", { method: "POST", body: form.value });
          density.value = await api(`/api/loading/density/${form.value.cart_id}`);
          await load();
        } catch (e) {
          msg.value = e.message;
          await load();
        }
      }
      onMounted(load);
      return { items, firings, form, density, msg, add, load, selectedFiring, retiredSelected,
               firingStateText: (s) => FIRING_STATE_LABELS[s] || s };
    },
    template: `
    <div class="panel">
      <h3>装窑明细</h3>
      <p class="muted">匣钵/棚板层位正式行登记；绑定窑次若已停用，页面读态即阻断，服务端同事务拒绝（kilnfire-11 甲路径）。</p>
      <div class="row">
        <div><label>窑车ID</label><input type="number" v-model.number="form.cart_id" /></div>
        <div>
          <label>绑定窑次（读态）</label>
          <select v-model.number="form.firing_id">
            <option :value="null">不绑定窑次（车层级位）</option>
            <option v-for="f in firings" :key="f.id" :value="f.id">
              {{ f.run_no }} · {{ firingStateText(f.state) }}
            </option>
          </select>
        </div>
        <div><label>匣钵</label><input v-model="form.sagger_code" /></div>
        <div><label>层位</label><input type="number" v-model.number="form.tier" /></div>
        <div><label>件数</label><input type="number" v-model.number="form.piece_count" /></div>
        <div><label>&nbsp;</label><button class="primary" :disabled="retiredSelected" @click="add">登记</button></div>
      </div>
      <p class="tag-bad" v-if="retiredSelected">窑次 {{ selectedFiring.run_no }} 已停用，禁止再写入正式装窑行。</p>
      <p class="tag-bad" v-if="msg">{{ msg }}</p>
      <p class="muted" v-if="density">密度：{{ density.piece_count }} 件 / {{ density.avg_per_tier }} 件每层</p>
    </div>
    <div class="panel">
      <table>
        <thead><tr><th>ID</th><th>车</th><th>绑定窑次</th><th>匣钵</th><th>层</th><th>件</th></tr></thead>
        <tbody>
          <tr v-for="it in items" :key="it.id">
            <td>{{ it.id }}</td><td>{{ it.cart_id }}</td><td>{{ it.firing_id || '—' }}</td><td>{{ it.sagger_code }}</td><td>{{ it.tier }}</td><td>{{ it.piece_count }}</td>
          </tr>
        </tbody>
      </table>
    </div>`,
  });
}
