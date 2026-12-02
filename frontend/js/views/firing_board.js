import { api } from "../api.js";
const { ref, onMounted, defineComponent } = Vue;

const STATE_LABELS = {
  draft: "草稿",
  ready: "待烧",
  firing: "烧成中",
  sealed: "曲线已封",
  finished: "已出窑",
  retired: "停用",
  void: "作废",
};

function stateText(state) {
  return STATE_LABELS[state] || state;
}

function stateBadgeClass(state) {
  if (state === "retired") return "tag-bad";
  if (state === "sealed" || state === "finished") return "tag-ok";
  return "muted";
}

export function createFiringBoard() {
  return defineComponent({
    name: "FiringBoard",
    setup() {
      const items = ref([]);
      const form = ref({ kiln_id: 1, cart_id: 1, glaze_batch_id: 1, run_no: "", target_peak_c: 1260, note: "" });
      const msg = ref("");
      async function load() {
        const res = await api("/api/firings");
        items.value = res.items || [];
      }
      async function create() {
        msg.value = "";
        try {
          await api("/api/firings", { method: "POST", body: form.value });
          await load();
        } catch (e) { msg.value = e.message; }
      }
      async function start(id) {
        try { await api(`/api/firings/${id}/start`, { method: "POST", body: {} }); await load(); }
        catch (e) { msg.value = e.message; }
      }
      async function finish(id) {
        try { await api(`/api/firings/${id}/finish`, { method: "POST", body: {} }); await load(); }
        catch (e) { msg.value = e.message; }
      }
      async function retire(it) {
        const reason = window.prompt(`停用窑次 ${it.run_no}？停用后装窑口禁止再写入正式装窑行。可填停用原因：`, it.retire_reason || "");
        if (reason === null) return;
        msg.value = "";
        try {
          await api(`/api/firings/${it.id}/retire`, { method: "POST", body: { reason } });
          await load();
        } catch (e) { msg.value = e.message; }
      }
      onMounted(load);
      return { items, form, msg, create, start, finish, retire, stateText, stateBadgeClass };
    },
    template: `
    <div class="panel">
      <h3>窑次看板</h3>
      <p class="muted">起烧前须接通测温仪空桩与湿度空桩；结束前须完成曲线封存。窑次档案停用后，装窑口同事务拦截，正式装窑行不再新增（kilnfire-11 甲路径）。</p>
      <div class="row">
        <div><label>窑炉ID</label><input type="number" v-model.number="form.kiln_id" /></div>
        <div><label>窑车ID</label><input type="number" v-model.number="form.cart_id" /></div>
        <div><label>釉料ID</label><input type="number" v-model.number="form.glaze_batch_id" /></div>
        <div><label>窑次号</label><input v-model="form.run_no" placeholder="F-日期-序号" /></div>
        <div><label>目标峰温</label><input type="number" v-model.number="form.target_peak_c" /></div>
        <div><label>&nbsp;</label><button class="primary" @click="create">开立窑次</button></div>
      </div>
      <p class="tag-bad" v-if="msg">{{ msg }}</p>
    </div>
    <div class="panel">
      <table>
        <thead><tr><th>ID</th><th>窑次号</th><th>窑/车</th><th>状态</th><th>封存</th><th>峰温目标</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="it in items" :key="it.id" :class="{ 'row-retired': it.state==='retired' }">
            <td>{{ it.id }}</td><td>{{ it.run_no }}</td>
            <td>{{ it.kiln_code }} / {{ it.cart_code }}</td>
            <td>
              <span :class="stateBadgeClass(it.state)">{{ stateText(it.state) }}</span>
              <span class="muted" v-if="it.state==='retired' && it.retire_reason">（{{ it.retire_reason }}）</span>
              <span class="muted" v-if="it.state==='retired' && it.retired_at">{{ it.retired_at }}</span>
            </td>
            <td :class="it.sealed ? 'tag-ok' : 'tag-bad'">{{ it.sealed ? '已封' : '未封' }}</td>
            <td>{{ it.target_peak_c }}</td>
            <td>
              <template v-if="it.state==='retired'">
                <span class="tag-bad">停用禁装</span>
              </template>
              <template v-else>
                <button class="ghost" @click="start(it.id)">起烧</button>
                <button class="ghost" @click="finish(it.id)">结束</button>
                <button class="ghost" @click="retire(it)">停用</button>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>`,
  });
}
