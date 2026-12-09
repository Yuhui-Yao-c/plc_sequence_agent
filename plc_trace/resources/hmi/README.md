# 现场名称索引

入口一的宿主是 OpenCode。`export-index.mjs` 使用 Node 自带模块和本目录中的 MT8000 解析器。只读取本地编译文件，输出 UTF-8 JSON。适配器当前核验首个 TG 设备组。局部布局缺失时查看 warnings。

若需预先导出索引，可单独执行以下命令。

```sh
node plc_trace/resources/hmi/export-index.mjs "mt8000/project" "hmi_index.json"
```

## 可移植格式

`plc.hmi-terms.v1` 顶层包含 `adapter`、`project_sha256`、`connections`、`warnings`。每个连接有唯一 `id` 和 `tags`。标签记录原始 `symbol`、`offset` 及 `uses`。每项用途记录 `role`、`window`、`control`、`offset`、`title` 和 `states`。状态有 `text`、`offset`，有明确值时记 `value`，仅有画面序号时记 `screen_state`，可附 `lang`。偏移按原始文件的字节计。名称和数组下标按完整 PLC 路径匹配。

| 证据 | 交付用途 |
| --- | --- |
| `direct` 主字段 | 控件原文和状态值为本写点实际使用的操作数命名。 |
| `pointText`、`point` | 同一控件表格行或点表中唯一匹配的点号提供点名。 |
| `binding` | 数值控件可与同一参数的 PLC 声明交叉核对，窗口名保留在证据中。 |
| `combo`、`auxiliary`、`shared`、`lamp`、事件及其它 | 索引保留原字段、原文及可用的操作码，便于人工核对。 |

MT8000 的 `Application.<GVL>.<变量路径>` 按 PLCopen 声明和本地遮蔽解析。无明确 PLC 摘要时，每个连接通过两组独立的 PLC 声明核对工程，其中一组须能解析到具体的数组元素或成员。只有一个通用开关时可使用已核实 PLC 摘要的索引。其它适配器可提供由工程通信映射核验的 `plc_symbol`、`plc_type`，并在索引顶层指定完整 `plc_sha256`。按作用域使用的绑定增加与 PLC 写点 `program` 相同的 `scope`。非 PLCopen 工程须有此作用域及明确的映射；例如 Sysmac 的程序名。多个连接都命中同一写点时进入核对台账。只有与源程序实际操作数相符的证据进入描述。设备属性、比例换算和物理地址若尚未解析，适配器应保留原始引用并将其角色标为候选。

本轮 `过程/evidence/hmi_bindings.json` 以分支 ID 或阶段 ID 保存原表达式、PLC 程序位置、所用文字、连接和控件位置。完整索引可移用于同一屏工程的其它采集。PLC 摘要、HMI 摘要和程序指纹用于追溯及续跑检查。

## 来源

`mt8000/ebpro-*.mjs` 来自 [HMI_sequence 的固定版本](https://github.com/Yuhui-Yao-c/HMI_sequence/tree/6c457a3787f2b1ec8e66dd5dd380ecda8acb3916/workflows/dsh-automation-inspector/assets)。版权和许可保存在 [LICENSE](mt8000/LICENSE)。项目内维护独立入口和 PLC 对照逻辑。
