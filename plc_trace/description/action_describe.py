# -*- coding: utf-8 -*-
"""动作描述生成器：A档=源码事实模板（机构词[文档]+动作词[成员词典]+引用），
B档=LLM工艺语义增强（批次机制+白名单校验+A档兜底）。
只读源码证据与预测产物；不读GT/人工表。每条描述可回溯引用。

用法:
  python -m plc_trace.description.action_describe a --run outputs/X           # A档 -> action_desc_a.csv
  python -m plc_trace.description.action_describe build --run outputs/X       # B档批次 -> batches_desc/*.input.json
  (OpenCode逐批写 batches_desc/*.result.json)
  python -m plc_trace.description.action_describe validate --run outputs/X    # 校验合并 -> action_desc_final.csv + action_desc_review.csv
"""
import argparse, json, os, re, sys, glob
from pathlib import Path
import pandas as pd

from plc_trace.paths import RESOURCE_ROOT
from plc_trace.runtime.run_layout import process_directory
from plc_trace.output.gen_workstation_xlsx import load_action_map, var_of, load_var_docs
from plc_trace.trace.trace_source_evidence import RELATION_TEXT
from plc_trace.trace.branch_report import BRANCH_FILE, delivery_evidence, observation_display_rows, read_observations, row_key, use_reading
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.description.branch_readings import branch_reading
from plc_trace.description.trace_description_report import (
    action_evidence_text, action_text, annotation_evidence_text, annotation_supplement, semantic_evidence, waiting_role,
)
from plc_trace.description.trace_description_context import (
    LEGACY_CLAUSE_SCHEMA, SCHEMA as TRACE_CONTEXT_SCHEMA, validate_context_result,
)

WORDBOOK = RESOURCE_ROOT / 'action_wordbook.json'
DASH_RE = re.compile(r'^[—…\-–\s]*$')
_A_FIELDS = ['行号', '开始标签', '结束标签', '动作变量', 'A档描述', '行性质']
_TRACE_DETAIL = re.compile(r'焊接|伸出|缩回|上升|下降|夹紧|松开|正转|反转|到位|完成')


def _tokens(value):
    return [s for item in str(value).split(';')
            if (s := item.strip()) and s.casefold() not in ('nan', 'none')]


def load_wb():
    with open(WORDBOOK, encoding='utf-8') as f:
        return json.load(f)


def clean_doc(d):
    """变量文档 -> 纯中文机构词（GrpComment 提取、<Sub/> 截断、去标签）。"""
    if not d:
        return ''
    s = str(d)
    m = re.search(r'<GrpComment_zh-cn>(.*?)</GrpComment_zh-cn>', s, re.S)
    if m:
        s = m.group(1)
    s = re.split(r'<Sub\s*/?>', s)[0]
    s = re.sub(r'<[^>]+>', '', s)
    s = s.replace('\\r', '').replace('\\n', '').strip()
    return s


def classify_root_word(root, docs, wb):
    """根 -> (机构词, 来源)。docs 精确 -> roots 前缀兜底 -> 原文。"""
    for key in (root, re.sub(r'\[\d+\]', '', root)):
        d = clean_doc(docs.get(key, ''))
        if d:
            return d, 'doc'
    base = re.match(r'[A-Za-z_\u4e00-\u9fff]+', root)
    base = base.group(0) if base else root
    for pre, w in sorted(wb['roots'].items(), key=lambda kv: -len(kv[0])):
        if base.startswith(pre):
            return w, 'prefix'
    return root, 'raw'


def describe_token(tok, docs, wb):
    """token -> dict(word, action, kind, ref) 或 None(破折号/空)。

    v9.25: 在处理 rest（成员链）时，提取具体变量名（如 Cy_Up1、Axis_Z1）
    查 variable_documentation.json，将变量文档注入 word 字段，使 B 档
    agent 能看到"上料平移顶升气缸"而非仅"EM01_顶盖上料模组"。
    """
    s = str(tok).strip()
    if not s or DASH_RE.match(s):
        return None
    root_m = re.match(r'([A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*(?:\[\d+\])?)', s)
    if not root_m:
        return {'word': s, 'action': '信号', 'kind': '信号', 'ref': s}
    root_full = root_m.group(1)
    rest = s[root_m.end():]
    rest = re.sub(r'^[\.\s]+', '', rest)
    root_idx = ''.join(re.findall(r'\[(\d+)\]', root_full))
    root_base = re.sub(r'\[\d+\]', '', root_full)
    word, src = classify_root_word(root_base, docs, wb)

    # v9.25: 从 rest 中提取具体变量名（第一个标识符），查变量文档。
    # 例如 EM01V.Cy_Up1.In.Auto_R → 提取 Cy_Up1 → 查 docs → "上料平移顶升气缸"
    # 用变量文档替换 word（比工位名更具体），使 B 档 agent 有更丰富的上下文。
    var_doc_word = ''
    if rest:
        first_var_m = re.match(r'([A-Za-z_]\w*)', rest)
        if first_var_m:
            var_name = first_var_m.group(1)
            # 查变量文档（尝试原名 + 去 [N] 后缀）
            for key in (var_name, re.sub(r'\[\d+\]', '', var_name)):
                d = clean_doc(docs.get(key, ''))
                if d:
                    var_doc_word = d
                    break
            if not var_doc_word:
                # 尝试 root_base.var_name 组合
                for key in (f'{root_base}.{var_name}', f'{root_base}.{var_name}'.split('.')[-1]):
                    d = clean_doc(docs.get(key, ''))
                    if d:
                        var_doc_word = d
                        break

    # 用变量文档替换 word（更具体），同时保留工位名作 fallback
    if var_doc_word:
        word = var_doc_word
        src = 'var_doc'
    if root_idx:
        word = f'{word}[{root_idx}]'
    chain = re.sub(r'\[\d+\]', '[N]', rest) if rest else ''
    last_seg = chain.split('.')[-1] if chain else ''
    sig = any(k and (k in chain or k == last_seg) for k in wb['signal_members'])
    action = None
    if chain:
        mb = wb['members'].get(chain)
        if not mb and '.' in chain:  # 两级成员链: 模块.成员
            mod, mem = chain.split('.', 1)
            modw = wb.get('modules', {}).get(mod)
            memw = wb['members'].get(mem) or wb['members'].get(re.sub(r'\[\d+\]', '[N]', mem))
            if modw and memw:
                action = f'{modw}·{memw}'
            elif memw:
                action = memw
            elif modw:
                action = modw
        if action is None:
            for pat, w in wb.get('member_patterns', {}).items():
                if re.fullmatch(pat, chain):
                    action = w
                    break
        if action is None:  # 前缀匹配仅限长键（≥6字符基串），防短前缀误吞语义
            for k, w in wb['members'].items():
                kb = k.upper().split('[')[0]
                if len(kb) >= 6 and chain.upper().startswith(kb):
                    action = w
                    break
        # v9.25: 如果 action 仍是英文原文（未被词典翻译），尝试用变量文档
        # 的最后一个成员链段翻译。例如 Cy_Up1.In.Auto_R 的 Auto_R → 查 members
        if action == chain or (action and re.search(r'[A-Za-z_]{3,}', action)):
            # 尝试提取最后一段查词典
            last_member = last_seg
            if last_member:
                for k, w in wb['members'].items():
                    kb = k.upper().split('[')[0]
                    if kb == last_member.upper():
                        action = w
                        break
        action = action or chain
    else:
        action = '置位信号'
        sig = True
    kind = '信号' if sig else '动作'
    return {'word': word, 'action': action, 'kind': kind, 'ref': s, 'src': src}


def describe_row(tokens, docs, wb):
    """行级A档描述 + 行性质。"""
    groups = []
    for t in tokens or []:
        d = describe_token(t, docs, wb)
        if not d:
            continue
        key = (d['word'], d['action'], d['kind'])
        g = next((x for x in groups if x[0] == key), None)
        if g:
            g[1].append(d['ref'])
        else:
            groups.append((key, [d['ref']]))
    desc = '; '.join(f'{k[0]}·{k[1]}' for k, _ in groups)
    kinds = {k[2] for k, _ in groups}
    if not groups:
        return '', '无动作变量'
    if kinds == {'信号'}:
        kind = '信号/标志'
    elif kinds == {'动作'}:
        kind = '机械动作'
    else:
        kind = '动作+信号'
    return desc, kind


def load_full_docs(run):
    """全量变量文档（all 全集 + clean 清理）。工位名逻辑(stations优先)不适用此处。"""
    p = os.path.join(run, 'variable_documentation.json')
    if not os.path.exists(p):
        return {}
    data = json.load(open(p, encoding='utf-8'))
    docs = {}
    for k, v in (data.get('all') or {}).items():
        c = clean_doc(v)
        if c:
            docs[k] = c
    return docs


def load_step_comments(run):
    """v9.21: Load step_comments.json (state_var=step_value -> Chinese comment).
    Returns {} when absent — callers fall back to CSV 动作描述 column."""
    p = os.path.join(run, 'step_comments.json')
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding='utf-8'))
        except Exception:
            return {}
    return {}


_STEP_PREFIX = re.compile(r'^步?\d+[，,\-：:]\s*')
_FLOW_MAP_RE = re.compile(r'\n\s*\d+.*?(?:流程|取|放|跳转)')
# Workflow-generated template texts (NOT source step comments) — filtered out
# so the variable-translation fallback handles these rows instead.
_TEMPLATE_RE = re.compile(
    r'相邻已观察|源码局部状态迁移|0状态已出现|触发.*到达信号.*参与接收条件'
    r'|步进保持|迁移（')


def clean_step_comment(raw: str):
    """Clean a source step comment for use as A-tier description.

    Strips leading '步N-' / 'N-' prefixes, takes the first meaningful line,
    and returns None for empty/template/flow-map-only comments.
    """
    s = str(raw or '').strip()
    if not s or s.lower() in ('nan', 'none'):
        return None
    # Filter workflow-generated template texts (not real source comments)
    if _TEMPLATE_RE.search(s):
        return None
    # Take first line (multi-line comments often contain flow maps)
    first_line = s.split('\n')[0].strip()
    # Strip leading step-number prefix: "步0-模式跳转" -> "模式跳转"
    first_line = _STEP_PREFIX.sub('', first_line).strip()
    if not first_line:
        return None
    # v9.21: clean English/variable artifacts from step comments
    # (same rules as extract_step_comments._clean_comment)
    first_line = first_line.replace('_', '')
    # Replace longer patterns first to avoid double-replacement
    for en, zh in [('Cu1', '铜1'), ('Cu', '铜'), ('AL1', '铝1'), ('AL', '铝'), ('Al', '铝'),
                   ('NG', '不良'), ('OK', '合格'), ('CCD', '视觉检测'), ('EIP', ''),
                   ('NC', ''), ('ID', '编号'),
                   ('A1相机', 'A1相机'),  # already has 相机, skip
                   ('A1', 'A1'),  # keep A1/B0/B1 as station identifiers (common in comments)
                   ('====', ''), ('圃', '')]:
        if en == 'A1相机':
            continue  # skip, no replacement needed
        first_line = first_line.replace(en, zh)
    # Remove remaining ASCII letter sequences ≥2 chars that are NOT station codes
    # (station codes = single letter + digits, e.g. A1, B0, B14 — keep these)
    # Variable names = 2+ letters or letters+digits, e.g. Cy114, NC11, AbsEx
    def _remove_var(m):
        s = m.group(0)
        # Keep single-letter station codes (A1, B14, etc.)
        if re.match(r'^[A-Z]\d+$', s):
            return s
        return ''
    first_line = re.sub(r'[A-Za-z]{1,}[A-Za-z0-9]*', _remove_var, first_line)
    first_line = re.sub(r'\s+', ' ', first_line).strip()
    if not first_line:
        return None
    return first_line


def cmd_a(run):
    run = str(process_directory(run))
    # v9.24: read prediction_collection_pairs.csv (available after predict,
    # before finish) so A-tier can be generated in the predict phase.
    # Fallback to final_prediction_pairs.csv for older runs that only have it.
    # v9.28: trace mode produces trace_collection_pairs.csv — check it FIRST
    # so trace mode uses its own pairs, not the workflow.create candidate pairs.
    src_csv = os.path.join(run, BRANCH_FILE)
    if not os.path.isfile(src_csv):
        src_csv = os.path.join(run, 'trace_collection_pairs.csv')
    if not os.path.exists(src_csv):
        src_csv = os.path.join(run, 'prediction_collection_pairs.csv')
    if not os.path.exists(src_csv):
        src_csv = os.path.join(run, 'final_prediction_pairs.csv')
    df = pd.read_csv(src_csv, dtype=str, encoding='utf-8-sig', keep_default_na=False)
    trace_evidence = delivery_evidence(run)
    p = os.path.join(run, 'action_desc_a.csv')
    if trace_evidence is not None:
        rows = []
        inputs = df.to_dict('records')
        branch_mode = Path(src_csv).name == BRANCH_FILE
        if branch_mode:
            inputs.extend(observation_display_rows(read_observations(run)))
        for i, r in enumerate(inputs):
            key = row_key(r)
            evidence = trace_evidence.get(key, {})
            desc = annotated_description(evidence)
            rows.append({
                '分支ID': r.get('分支ID', ''), '描述ID': key, '行号': i,
                '开始标签': r['开始标签'], '结束标签': r['结束标签'],
                '动作变量': r.get('动作变量', ''), 'A档描述': desc,
                '行性质': '源码步序' if desc else '待核验',
            })
        fields = _A_FIELDS + (['分支ID', '描述ID'] if branch_mode else [])
        pd.DataFrame(rows, columns=fields).to_csv(p, index=False, encoding='utf-8-sig')
        print(f"Trace A档: {sum(bool(r['A档描述']) for r in rows)}/{len(rows)}行通过注释或源码逻辑核对")
        return p

    wb = load_wb()
    docs = load_full_docs(run)
    amap = load_action_map(run)
    sc_map = load_step_comments(run)
    rows = []
    n_step_json = 0   # descriptions from step_comments.json (source ST // comments)
    n_csv_comment = 0  # descriptions from CSV 动作描述 column (codesys step comments)
    n_empty = 0       # no step comment available — description left empty for B-tier
    for i, r in df.iterrows():
        s = str(r['开始标签'])
        e = str(r['结束标签'])
        vs = var_of(s)
        m = re.search(r'=\s*(\S+)\s*$', s)
        toks = amap.get((vs, m.group(1)), []) if (vs and m) else []
        # Translate action variables for kind classification (goes to 动作变量 column only)
        var_desc, var_kind = describe_row(toks, docs, wb)
        # v9.21: priority 1 — step_comments.json (extracted from source ST // comments)
        desc = ''
        if s in sc_map:
            desc = sc_map[s]
            kind = var_kind if toks else '步进'
            n_step_json += 1
        else:
            # v9.20: priority 2 — CSV 动作描述 column (codesys step comments like "20-请求取料")
            step_comment = clean_step_comment(r.get('动作描述', ''))
            if step_comment:
                desc = step_comment
                kind = var_kind if toks else '步进'
                n_csv_comment += 1
            else:
                # v9.21: no step comment available — leave description empty for B-tier LLM.
                # Variable translation is NOT put in the description column (it contains
                # English/variable names). It goes only to the 动作变量 column for reference.
                desc = ''
                kind = var_kind if toks else '步进'
                n_empty += 1
        rows.append({'行号': i, '开始标签': s, '结束标签': e,
                     '动作变量': '; '.join(toks), 'A档描述': desc, '行性质': kind})
    out = pd.DataFrame(rows, columns=_A_FIELDS)
    out.to_csv(p, index=False, encoding='utf-8-sig')
    stat = out['行性质'].value_counts().to_dict() if '行性质' in out.columns and len(out) > 0 else {}
    print(f'A档完成: {len(out)}行 -> {p}')
    print(f'行性质: {stat}')
    print(f'描述来源: 步注释JSON={n_step_json} CSV步注释={n_csv_comment} 待LLM补充={n_empty}')
    return p


def _description_run_id(run):
    manifest = Path(run) / 'workflow_manifest.json'
    if manifest.is_file():
        return json.loads(manifest.read_text(encoding='utf-8')).get('run_id')
    return None


def cmd_build(run, batch_size=40):
    run = str(process_directory(run))
    p = os.path.join(run, 'action_desc_a.csv')
    df = pd.read_csv(p, dtype=str, encoding='utf-8-sig', keep_default_na=False)
    # Includes original titles which failed the source wording review.
    df = df[df['A档描述'].fillna('').str.strip() == ''].reset_index(drop=True)
    outdir = Path(run) / 'batches_desc'
    outdir.mkdir(exist_ok=True)
    trace_evidence = delivery_evidence(run)
    run_id = _description_run_id(run)
    if trace_evidence is not None:
        if '描述ID' in df:
            df = df.drop_duplicates('描述ID')
        return _build_trace_batches(df, outdir, trace_evidence, batch_size, run_id)
    # Rebuild only the inputs. Results are matched to the current batch and source basis.
    for f in outdir.glob('*.input.json'):
        f.unlink()
    if len(df) == 0:
        print(f'B档批次: 0行需LLM补充（全部有步注释）')
        return 0
    docs = load_full_docs(run)
    wb = load_wb()
    sc_map = load_step_comments(run)
    # 跨行上下文：全表相邻行（工位+A档描述+步注释）
    full = pd.read_csv(p, dtype=str, encoding='utf-8-sig', keep_default_na=False)
    ctx = []
    for _, r in full.iterrows():
        ws = classify_root_word(str(r['开始标签']).split('.')[0], docs, wb)[0]
        a_desc = str(r.get('A档描述', '') or '').strip()
        # v9.25: 加入步注释作为上下文（start 和 end 标签的注释）
        start_sc = sc_map.get(str(r['开始标签']), '')
        end_sc = sc_map.get(str(r['结束标签']), '')
        ctx.append({'ws': ws, 'a': a_desc, 'sc': start_sc or end_sc})
    nb = 0
    for bi in range(0, len(df), batch_size):
        chunk = df.iloc[bi:bi + batch_size]
        rows = []
        for j, (_, r) in enumerate(chunk.iterrows()):
            # 在全表中找到当前行的位置以获取上下文
            rid = str(r['行号'])
            full_idx = full.index[full['行号'] == rid].tolist()
            gi = full_idx[0] if full_idx else 0
            # v9.29: id uses stable label key "start|||end" so result.json survives
            # re-runs even if row order shifts.  rid (行号) kept for review display.
            label_key = row_key(r)
            toks = _tokens(r['动作变量'])
            tdocs = []
            for t in toks:
                d = describe_token(t, docs, wb)
                tdocs.append({'tok': t, 'word': d['word'] if d else '', 'action': d['action'] if d else ''})
            # v9.25: 加入当前行的步注释（start/end 标签对应的源码注释）
            cur_start_sc = sc_map.get(str(r['开始标签']), '')
            cur_end_sc = sc_map.get(str(r['结束标签']), '')
            rows.append({'id': label_key, 'row_id': rid, 'start': r['开始标签'], 'end': r['结束标签'],
                         'a_desc': r['A档描述'], 'kind': r['行性质'], 'tokens': tdocs,
                         'step_comment': cur_start_sc or cur_end_sc,
                         'prev': ctx[gi - 1] if gi > 0 else None,
                         'next': ctx[gi + 1] if gi + 1 < len(ctx) else None})
        nb += 1
        payload = {'batch_id': nb, 'rows': rows,
                    'rules': {'max_len': 25,
                             'refs_must_be_tokens': True,
                             'verbs_whitelist': wb['verbs_whitelist'],
                             'no_invented_tokens': True,
                             'allow_generic_mechanism_words': True,
                             'desc_must_be_chinese_only': True},
                    'task': '为每行生成一句简短的纯中文工艺动作描述（如"Z轴下降到取料位""夹紧气缸张开""支架上料Z轴伺服定位"）。'
                            '一行只描述一个主要动作重点，不要把所有tokens拼接到一起。'
                            '多token时选择最核心的机械动作（伺服定位>气缸动作>信号），忽略次要信号和报警。'
                            '有step_comment时优先使用步注释。参考prev/next的sc获取上下文。'
                            '描述不含变量名/英文/ASCII标识符，长度≤20字符。'
                            '允许使用Z轴/X轴/Y轴/R轴/气缸/电夹爪/吸盘/机器人等通用机构词。'
                            'refs字段填写该行所有token的原始变量名。'}
        if run_id:
            payload['run_id'] = run_id
            payload['task'] += '结果原样回传本批次 run_id 和 batch_id。'
        with open(os.path.join(outdir, f'batch_{nb:03d}.input.json'), 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f'B档批次: {nb}批 / {len(df)}行（待LLM补充） -> {outdir}')
    return nb


def _build_trace_batches(df, outdir, evidence, batch_size, run_id):
    if batch_size < 1:
        raise ValueError('B档batch_size须大于0')
    rows = []
    for _, row in df.iterrows():
        key = row_key(row)
        info = evidence.get(key, {})
        context = info.get('description_context', {})
        if not context and not info.get('b_evidence') and '描述ID' in row and not row.get('分支ID'):
            continue  # A historical observation can have no surviving local source evidence.
        if context.get('schema') != TRACE_CONTEXT_SCHEMA:
            raise ValueError('Trace描述上下文需更新，请用当前版本运行trace --force以重建证据包')
        rows.append({
            'id': key, 'basis': info['basis'], 'start': row['开始标签'],
            'end': '' if info['relation'] == 'start_step' else row['结束标签'], 'context': context,
        })
    chunks, chunk, size = [], [], 0
    for row in rows:
        row_size = len(json.dumps(row, ensure_ascii=False))
        if chunk and (len(chunk) >= batch_size or size + row_size > 80_000):
            chunks.append(chunk); chunk, size = [], 0
        chunk.append(row); size += row_size
    if chunk:
        chunks.append(chunk)
    for path in outdir.glob('*.input.json'):
        path.unlink()
    count = 0
    for count, chunk in enumerate(chunks, 1):
        payload = {
            'batch_id': count, 'schema': TRACE_CONTEXT_SCHEMA,
            'rows': chunk,
            'task': (
                '为起始步写中文动作分句actions。每个分句说明具体机构或处理对象及动作，保留有证据的目标位和多个动作对象。'
                '逐项核验context.required_actions，为每个锚点提交{action_ref: ID}。锚点包含对象、指令、目标及原始证据引用。'
                '优先用同一symbol的exact_mapping和已绑定的HMI名称，确切的XML名称可保留其设备编号。'
                'name_hints只提示检索方向，须回查本作用域的实例、命令与反馈，禁止据此补写工艺名、方向、到位或归属。'
                '如有branch_semantic，结合本写点的指令使能、互斥旁路与放行条件组织表述。'
                '其他动作提交{subject, action, source_ref, subject_symbol, evidence_refs}。'
                'source_ref指向本步指令效果、控制条件或注释。证据有subjects时，从同一项选择完整symbol作为subject_symbol。'
                '核对step_semantics中的本步指令、反馈、读写条件、对端来源及未决项。observations只作实测背景，不能推断信号发生顺序或分摊时长。'
                '存在required_release时必须提交一次{release_ref: required_release, names: {完整操作数: 中文工艺名}}，配合必需动作锚点。'
                '多路或并联条件优先引用step_semantics.release_ref。names可省略，只能给本条件及latch.target命名，不含动作、条件、极性或比较关系。'
                'routing提供共同选路依据，可单独提交{route_ref: routing.route_ref, names: {符号: 工艺名}}，不能据此选择实际出口。'
                '同极性串联触点可只填release_ref与group_name。过长的串联条件可另以focus列出核对重点的完整符号，整组并联条件一并保留。'
                '本步线圈写入可单独提交{write_ref: step_semantics.writes中的write_ref, name: 对象名}，按源码渲染置位或复位。'
                '原注仅作命名线索，逐个核实对象，不能据此断言完成或等待。缺乏命名依据时保留原符号。'
                '单个必要触点可引用step_condition，填写condition_use为wait或check，省略action和target，程序根据触点极性渲染。'
                '所选对象带numeric_predicate时只填subject、source_ref、subject_symbol和condition_use，省略action和target，由程序渲染源码数值判据。'
                'source_write写入保留对象、值和门控。定位命令、结果写入和反馈判断分别描述，避免把条件说成执行动作。'
                '如引用本步注释且其中明确包含对象和动作，可省略subject_symbol。'
                '有目标时填写target，引用实参时用target_parameter写出同一调用中的形参名。'
                'branch_selector表示不同源码出口要求同一信号取相反的值。绑定该信号，填写condition_use=check，省略action和target。'
                '工艺词和kind按当前工程表达。命名类比只用于识别对象，不能当动作依据。'
                '步号不匹配的注释仅作上下文。区分指令、反馈与完成，区分超时监控和正常等待。'
                '明确为物料交接等待时，可在wait分句附material_flow：side为upstream（待料）或downstream（堵料），peer_quote及handoff_quote分别原样引用所选subject的label中的交接方与物料交接。缺少任一依据就省略。保留basis、kind及reasoning。缺证据时提交ok=false和明确的reason。交付描述由通过的分句合成。'
            ),
        }
        if run_id:
            payload['run_id'] = run_id
            payload['task'] += '结果原样回传本批次 run_id 和 batch_id。'
        path = outdir / f'batch_{count:03d}.input.json'
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'Trace B档: 全部{len(rows)}项按本轮源码证据复核描述，{count}批')
    return count


def _description_issue(desc, vocabulary):
    if not desc:
        return '空描述'
    if len(desc) > 30:
        return f'超长{len(desc)}'
    identifiers = re.findall(r'[A-Za-z_][A-Za-z0-9_\[\]\.]*', desc)
    if any(len(word) >= 2 for word in identifiers):
        return '描述含英文或变量名'
    fragments = re.findall(r'[\u4e00-\u9fff]{2,}', desc)
    unknown = [part for part in fragments
               if not any(part in word or word in part for word in vocabulary)]
    return f'词汇待核: {unknown[:3]}' if unknown else ''


def _description_results(run, run_id):
    results, missing, invalid = {}, [], []
    inputs = sorted((run / 'batches_desc').glob('*.input.json'))
    for path in inputs:
        batch = json.loads(path.read_text(encoding='utf-8-sig'))
        result_path = path.with_name(path.name.replace('.input.json', '.result.json'))
        if not result_path.is_file():
            missing.append(result_path.name)
            continue
        try:
            result = json.loads(result_path.read_text(encoding='utf-8-sig'))
            if (result['batch_id'] != batch['batch_id'] or not isinstance(result['descs'], dict)
                    or (run_id and (batch.get('run_id') != run_id or result.get('run_id') != run_id))):
                raise ValueError('batch or run mismatch')
        except (OSError, ValueError, KeyError, TypeError):
            invalid.append(result_path.name)
            continue
        for row in batch['rows']:
            key = row['id'] if row['id'] in result['descs'] else row.get('row_id')
            if key in result['descs']:
                results[row['id']] = result['descs'][key]
    return results, {
        'b_tier_input_count': len(inputs),
        'b_tier_result_count': len(inputs) - len(missing) - len(invalid),
        'missing_b_tier_batches': missing,
        'invalid_b_tier_batches': invalid,
    }


def _validate_trace_result(result, evidence, allowed):
    if evidence.get('description_context'):
        return validate_context_result(result, evidence['description_context'])
    if not isinstance(result, dict) or result.get('basis') != evidence['basis']:
        return None, 'B档证据版本不匹配'
    if result.get('ok') is not True:
        return None, str(result.get('reason') or 'B档证据不足')
    refs = result.get('evidence_refs')
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str):
        return None, 'B档须引用一条本行主指令证据'
    command = next((c for c in evidence['b_evidence'] if c['id'] == refs[0]), None)
    if command is None or result.get('kind') != command['kind']:
        return None, 'B档引用或指令类别与本行证据不符'
    desc = result.get('desc')
    if not isinstance(desc, str) or command['operation'] not in desc:
        return None, 'B档描述缺少指令对应的动作'
    comment = command['description_comment']
    if any(word not in comment for word in _TRACE_DETAIL.findall(desc)):
        return None, 'B档描述的方向、工艺或完成状态缺少源码注释支持'
    words = set(re.findall(r'[\u4e00-\u9fff]{2,}', comment)) | {command['operation']}
    issue = _description_issue(desc.strip(), allowed | words)
    if issue:
        return None, issue
    return {'desc': desc.strip(), 'kind': command['kind'], 'refs': refs}, ''


def _validate_trace(run, a, evidence, allowed, stats):
    run = Path(run)
    results, counts = _description_results(run, _description_run_id(run))
    counts.update(a_sourced=0, b_candidates=0, unresolved_rows=0, b_tier_pending_rows=0,
                  b_tier_invalid_rows=0)
    rows, review = [], []
    first_writes = {}
    if any(item.get('hmi') for item in evidence.values()):
        first_writes = {(row['开始标签'],row['结束标签']):row.get('首个源码分支') for row in read_observations(run)}
    for row in a.to_dict('records'):
        candidate = {}
        key = row_key(row)
        info = evidence.get(key, {})
        desc, kind, refs = annotated_description(info), row['行性质'], info.get('description_refs', [])
        source = info.get('description_source', '') or '待核验'
        status, reason = '证据待核验', ''
        if desc:
            counts['a_sourced'] += 1
            status = '源码注释'
        elif info.get('description_context') or info.get('b_evidence'):
            if key not in results:
                status, reason = 'B档待处理', '缺少本行B档结果'
                counts['b_tier_pending_rows'] += 1
            else:
                candidate, reason = _validate_trace_result(results[key], info, allowed)
                if candidate:
                    desc, kind, refs = candidate['desc'], candidate['kind'], candidate['refs']
                    source, status = 'B档(上下文推断)', 'LLM推断待核验'
                    reason = 'B档引用通过，工艺语义待核验'
                    counts['b_candidates'] += 1
                elif (info.get('description_context', {}).get('schema') in (TRACE_CONTEXT_SCHEMA, LEGACY_CLAUSE_SCHEMA)
                      and not (isinstance(results[key], dict) and results[key].get('basis') == info['basis']
                               and results[key].get('ok') is False and isinstance(results[key].get('reason'), str)
                               and results[key]['reason'].strip())):
                    status = 'B档待修订'
                    counts['b_tier_invalid_rows'] += 1
                    counts['b_tier_pending_rows'] += 1
                else:
                    counts['unresolved_rows'] += 1
        else:
            relation = info.get('relation')
            reason = ('缺少可用于描述的本网络证据' if relation == 'direct'
                      else RELATION_TEXT.get(relation, '缺少Trace源码证据，需重跑'))
            counts['unresolved_rows'] += 1
        # Keep the normal B review and its evidence contract. Only a completed
        # negative review (or no B context) can fall back to a literal XML fact.
        fallback = info.get('source_fallback')
        result = results.get(key)
        reviewed = (isinstance(result, dict) and result.get('basis') == info.get('basis')
                    and result.get('ok') is False and isinstance(result.get('reason'), str) and result['reason'].strip())
        if status == '证据待核验' and fallback and (reviewed or not (info.get('description_context') or info.get('b_evidence'))):
            info = dict(info)
            use_reading(info, fallback['reading'], fallback['refs'])
            desc, source, refs = info['description'], info['description_source'], info['description_refs']
            status, reason = '源码注释', ''
            counts['a_sourced'] += 1
            counts['unresolved_rows'] -= 1
        wait, wait_ref = waiting_role(info, row['开始标签'], candidate, results.get(key))
        if candidate and not candidate.get('uses_release') and (profile := info.get('branch_semantic')):
            note = branch_reading(profile, desc, inferred=True)
            cited_subjects = {clause['subject_symbol'].casefold() for clause in (results[key].get('actions') or ())
                              if isinstance(clause, dict) and clause.get('subject_symbol')}
            already_described = profile['symbols'] and all(symbol.casefold() in cited_subjects for symbol in profile['symbols'])
            if note and not (note['kind'] == 'guard' and already_described):
                desc = note['text']
        if status == '源码注释' and '描述ID' in row:
            desc = action_text(desc, row['开始标签'])
        record = {k: row[k] for k in ('行号', '开始标签', '结束标签', '动作变量', '分支ID', '描述ID') if k in row}
        rows.append({
            **record, '动作描述': desc, '行性质': kind, '描述来源': source,
            '描述状态': status, '证据引用': '; '.join(refs),
            '推断依据': candidate.get('reasoning', '') if status == 'LLM推断待核验' else '',
            '证据等级': candidate.get('evidence_level', '') if status == 'LLM推断待核验' else '源码注释' if desc else '',
            '注释补充': annotation_supplement(info) if status == '源码注释' else '',
            '证据': '\n'.join(filter(None, [action_evidence_text(info, candidate), *semantic_evidence(info)])) if candidate else annotation_evidence_text(info),
            '等待判定': wait, '等待依据': wait_ref, '待核原因': reason,
        })
        if wording := info.get('named_wording'):
            from plc_trace.description.named_wording import naming_evidence
            rows[-1]['证据'] += '\n' + naming_evidence(wording)
        confirmed = row.get('分支ID') or first_writes.get((row['开始标签'],row['结束标签']))
        if desc and confirmed == key and (note := info.get('hmi')):
            from plc_trace.description.hmi_delivery import describe, evidence_text
            result = rows[-1]
            result['动作描述'] = describe(desc, note)
            result['描述来源'] = ('A档(源码逻辑)' if note.get('annotation_conflict') else source) + '+HMI'
            if note.get('annotation_conflict'):
                reason = '步注释与本出口的必要状态不一致，详见 HMI 命名依据'
                result['待核原因'] = reason
            result['证据'] = '\n'.join(filter(None, (result['证据'], evidence_text(note))))
        if reason:
            review.append({**record, '描述状态': status, '原因': reason})
    fields = ['行号', '开始标签', '结束标签', '动作变量'] + [k for k in ('分支ID', '描述ID') if k in a]
    out = run / 'action_desc_final.csv'
    columns = fields + ['动作描述', '行性质', '描述来源', '描述状态', '证据引用', '推断依据', '证据等级', '注释补充', '证据', '等待判定', '等待依据', '待核原因']
    pd.DataFrame(rows, columns=columns).to_csv(out, index=False, encoding='utf-8-sig')
    pd.DataFrame(review, columns=fields + ['描述状态', '原因']).to_csv(
        run / 'action_desc_review.csv', index=False, encoding='utf-8-sig')
    counts['description_review_count'] = len(review)
    counts['description_total'] = len(rows)
    counts['description_filled'] = counts['a_sourced'] + counts['b_candidates']
    if stats is not None:
        stats.update(counts)
    print(f'Trace动作描述: 源码注释{counts["a_sourced"]}行，B档候选{counts["b_candidates"]}行，'
          f'证据待核{counts["unresolved_rows"]}行，B档待处理{counts["b_tier_pending_rows"]}行')
    return str(out)


def cmd_validate(run, *, stats=None):
    """Validate the current batch protocol and produce descriptions and review."""
    run = str(process_directory(run))
    a = pd.read_csv(os.path.join(run, 'action_desc_a.csv'), dtype=str, encoding='utf-8-sig', keep_default_na=False)
    evidence = delivery_evidence(run)
    if evidence is not None and all(info.get('description_context') or not info.get('b_evidence')
                                    or info.get('description') for info in evidence.values()):
        return _validate_trace(run, a, evidence, set(), stats)
    wb = load_wb()
    verbs = set(wb['verbs_whitelist'])
    word_allow = set()
    for w in wb['members'].values():
        word_allow.add(w)
    for w in wb.get('modules', {}).values():
        word_allow.add(w)
    for w in wb['roots'].values():
        word_allow.add(w)
    # v9.21: generic mechanism words allowed in B-tier descriptions (not required
    # to be in tokens — these are universal engineering terms like Z轴/X轴/气缸).
    _GENERIC_MECH = {
        'Z轴', 'X轴', 'Y轴', 'R轴', '气缸', '电夹爪', '电爪', '吸盘', '机器人',
        '移载机构', '升降机构', '夹爪', '真空', '夹具', '机械手', '伺服',
        '取料位', '放料位', '安全位', '焊接位', '原点', '取盘位', '放盘位',
        '待料位', '检测位', '上料位', '下料位', '放料', '取料', '到', '回',
        '开始', '结束', '完成', '到位', '信号', '等待', '请求', '允许',
        '下降', '上升', '平移', '旋转', '前进', '后退', '伸出', '缩回',
        '夹紧', '张开', '松开', '吸附', '破真空', '回零', '复位', '移栽',
        '扫码', '检测', '焊接', '点胶', '贴胶', '拍照', '数据', '传递',
        '进站', '出站', '触发', '确认', '计时', '屏蔽', '判断', '预留',
        '模式', '跳转', '流程', '循环', '工位', '载具', '物料', '电芯',
        '顶盖', '转接片', '底托', '蓝胶', '吸塑盘', '铝壳', '入壳',
        '合芯', '下料', '上料', '治具', '回流', '备料', '热熔',
        '步进过渡', '信号触发', '待人工补充',
    }
    allowed = verbs | word_allow | _GENERIC_MECH
    if evidence is not None:
        return _validate_trace(run, a, evidence, allowed, stats)
    docs = load_full_docs(run)
    # 每行重算机构词/动作词集合（与A档同源），作为子代理可引用词汇
    # v9.29: row_lex keyed by BOTH label_key "start|||end" (stable) and 行号 (legacy).
    # Matching prefers label_key so result.json survives row-order changes on re-run.
    row_lex = {}
    row_lex_by_rid = {}
    label_to_rid = {}
    for _, r in a.iterrows():
        toks = _tokens(r['动作变量'])
        words, actions = [], []
        for t in toks:
            d = describe_token(t, docs, wb)
            if d:
                words.append(d['word'])
                actions.append(d['action'])
        rid = str(r['行号'])
        label_key = row_key(r)
        lex = (toks, words, actions)
        row_lex[label_key] = lex
        row_lex_by_rid[rid] = lex
        label_to_rid[label_key] = rid
    bmap = {}
    issues = []
    run_id = _description_run_id(run)
    if run_id:
        scoped, counts = _description_results(Path(run), run_id)
        entries = scoped.items()
        issues.extend(('', f'批次不属于本轮或结果格式不符：{name}') for name in counts['invalid_b_tier_batches'])
        if stats is not None:
            stats.update(counts)
    else:
        entries = []
        for fp in sorted(glob.glob(os.path.join(run, 'batches_desc', '*.result.json'))):
            with open(fp, encoding='utf-8') as stream:
                entries.extend(json.load(stream).get('descs', {}).items())
    for rid, d in entries:
        if not d.get('ok'):
            issues.append((rid, f"B档标记不可用: {d.get('reason', '')}"))
            continue
        desc = str(d.get('desc', '')).strip()
        refs = [str(x).strip() for x in d.get('refs', [])]
        # v9.29: match by label_key first, fall back to 行号 (legacy result.json)
        if rid in row_lex:
            toks, words, actions = row_lex[rid]
            match_rid = label_to_rid.get(rid, rid)
        elif rid in row_lex_by_rid:
            toks, words, actions = row_lex_by_rid[rid]
            match_rid = rid
        else:
            issues.append((rid, '行号/标签键不存在'))
            continue
        bad = [x for x in refs if x not in toks]
        if bad:
            issues.append((rid, f'引用超出该行动作变量: {bad[:2]}'))
            continue
        row_words = set(re.findall(r'[\u4e00-\u9fff]{2,}', ' '.join(words)))
        row_words |= set(re.findall(r'[\u4e00-\u9fff]{2,}', ' '.join(actions)))
        row_words |= set(re.findall(r'[\u4e00-\u9fff]{2,}', str(a[a['行号'] == match_rid]['A档描述'].iloc[0])))
        issue = _description_issue(desc, allowed | row_words)
        if issue:
            issues.append((rid, issue))
            continue
        bmap[match_rid] = {'desc': desc, 'refs': refs, 'kind': d.get('kind') or a[a['行号'] == match_rid]['行性质'].iloc[0]}
    rows = []
    n_b = 0
    n_a = 0
    n_empty = 0
    for _, r in a.iterrows():
        rid = str(r['行号'])
        if rid in bmap:
            d = bmap[rid]
            desc, kind, src = d['desc'], d['kind'], 'B档(LLM工艺语义)'
            n_b += 1
        elif str(r['A档描述']).strip().casefold() not in ('', 'nan', 'none'):
            desc, kind, src = r['A档描述'], r['行性质'], 'A档(源码步注释)'
            n_a += 1
        else:
            desc, kind, src = '', r['行性质'], '待补充'
            n_empty += 1
        rows.append({'行号': rid, '开始标签': r['开始标签'], '结束标签': r['结束标签'],
                     '动作变量': r['动作变量'], '动作描述': desc, '行性质': kind, '描述来源': src})
    final = pd.DataFrame(rows)
    fp = os.path.join(run, 'action_desc_final.csv')
    final.to_csv(fp, index=False, encoding='utf-8-sig')
    rv = pd.DataFrame([{'行号': rid, '原因': why,
                        '兜底A档': a[a['行号'] == str(rid)]['A档描述'].iloc[0] if not a[a['行号'] == str(rid)].empty else ''}
                       for rid, why in issues])
    rp = os.path.join(run, 'action_desc_review.csv')
    rv.to_csv(rp, index=False, encoding='utf-8-sig')
    print(f'最终动作描述: {len(final)}行 (B档 {n_b} / A档步注释 {n_a} / 待补充 {n_empty}) -> {fp}')
    if issues:
        print(f'待核验: {len(issues)}条 -> {rp}')
    else:
        print('待核验: 0条')
    return fp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=('a', 'build', 'validate'))
    ap.add_argument('--run', required=True)
    ap.add_argument('--batch-size', type=int, default=40)
    x = ap.parse_args()
    if x.cmd == 'a':
        cmd_a(x.run)
    elif x.cmd == 'build':
        cmd_build(x.run, x.batch_size)
    else:
        cmd_validate(x.run)


if __name__ == '__main__':
    main()
