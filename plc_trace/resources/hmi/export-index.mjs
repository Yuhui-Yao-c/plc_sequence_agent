// Standalone MT8000 adapter. All inputs and outputs are local files.
import { readFileSync, writeFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { readSections } from './mt8000/ebpro-format.mjs'
import { prepareLayout } from './mt8000/ebpro-layout.mjs'
import { buildVariables } from './mt8000/ebpro-variables.mjs'

const [input, output] = process.argv.slice(2)
const data = readFileSync(input)
const index = {
  schema: 'plc.hmi-terms.v1',
  adapter: 'easybuilder-mt8000/0.3.2-hmi.5',
  project_sha256: createHash('sha256').update(data).digest('hex'),
  connections: [], warnings: [],
}
function decode() {
  if (!data.subarray(0, 12).equals(Buffer.from('MT8000Series'))) {
    index.warnings.push('未识别 MT8000Series 编译工程签名')
    return
  }
  const sections = readSections(data)
  index.warnings.push(...sections.warnings)
  if (!sections.tags || !sections.runtime || !sections.handles || !sections.names) {
    index.warnings.push('工程缺少可核验的标签、窗口或文字句柄区段')
    return
  }
  const layout = prepareLayout(data, sections)
  const handles = sections.handles.filter(h => h.recs.length).map(h => ({handle:h.index, recs:h.recs}))
  const { tags, uses, labels, points } = buildVariables(sections, layout, handles)
  const controls = new Map(sections.controls.map(c => [c.windowId + '/' + c.ordinal, c]))
  function origin(w, c) {
    const ctrl = controls.get(w + '/' + c)
    return {window:w, title:sections.names.get(w)?.name || '', control:c, type:ctrl.type, offset:ctrl.off}
  }
  // Export a register-state ordinal only for a recognized selector or lamp
  // with the displayed value bound to the main address. Keep other ordinals as UI data.
  function stateField(u, record) {
    const ctrl = controls.get(u.w + '/' + u.c)
    const layout = {TS:99, BL:69, MS:145, OL:179}
    const direct = u.mode === 'direct' && u.fields.includes(15) && layout[ctrl.type] === ctrl.size
    return direct ? {value:record.state} : {screen_state:record.state}
  }
  const rows = tags.map(t => ({symbol:t.name, offset:t.off, index:t.index, type_code:t.typeCode, uses:uses[t.index].map(u => ({
    ...origin(u.w, u.c), role:u.mode, fields:u.fields, actions:u.actions, text_control:u.source, table:u.table,
    states:(labels.get(u.h) || []).filter(r => r.text.trim()).map(r => ({
      ...stateField(u, r), text:r.text, lang:r.lang, offset:r.at,
    })),
  }))}))
  for (const p of points) if (p.tags.length === 1) {
    rows[p.tags[0]].uses.push({...origin(p.w, p.c), role:'point', code:p.code,
      states:[{text:p.text, offset:p.off}]})
  }
  index.connections.push({id:String(sections.tags.device), tags:rows})
}
decode()
writeFileSync(output, JSON.stringify(index))
