# 真实语料解析压测与 Phase 2 前置验收

报告中的 `artifacts/` 链接指向本地验收记录。公开仓库保留结果说明和复现脚本，原始语料按 [来源清单](../eval_fixtures/real_public/SOURCES.md) 获取。

日期：2026-11-27（北京时间）。状态：真实语料及纯解析压测完成；真模型端到端评测未启动。

## 语料与配置

- `eval_fixtures/real_public/knowledge/` 已有三份 PingCAP 官方中文 Markdown：监控框架、主备容灾、性能调优，分别覆盖监控运维和有适用条件的高可用/性能数据。三份本地 SHA-256 均与 [SOURCES.md](../eval_fixtures/real_public/SOURCES.md) 一致；五份指定 PDF 同样通过清单哈希核对。无需补下载或改写原件。
- 以项目 Chat 和 Embedding 的实际配置加载器检查个人开发副本。二者均返回缺失配置；副本没有 `.env`，也未发现相应密钥环境变量。未尝试外部模型调用。
- 本轮使用全新回环 PostgreSQL 实例、空库 `real_parse` 和独立上传路径，Alembic 迁移至 `1a31e22aaf6e`，关闭飞书、公开情报。在真实服务层执行上传和排队，每份依次启动一个真实 `python -m app.cli.worker --once` 进程，查询数据库中的任务终态与条款记录。并发度为 1，每份运行一次，结果用于基线对照，不能推断吞吐和稳定性。

## 纯解析实测

总耗时从写入上传制品开始，到对应 Worker 完成并退出；包含进程启动、数据库排队、文件校验、解析和写库。Worker 记录耗时来自 `TenderParseVersion.resource_usage.duration_ms`，不含上传排队和进程启动。图片探查单独计时。

| 真实原件 | 页数 | 总耗时（秒） | Worker 记录（秒） | Worker 写入条款 | 整页无文本 | 含图片资源页 | 疑似半扫描页 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 安徽税务局电子公文系统升级 | 87 | 5.240 | 1.196 | 87 | 0 | 0 | 0 |
| 内蒙古蒙速办数字身份及等保测评 | 34 | 5.193 | 1.519 | 34 | 0 | 0 | 0 |
| 上海黄浦区多格合一系统 | 84 | 5.123 | 1.561 | 84 | 0 | 1 | 0 |
| 北京温榆河公园软件开发与信息资源建设 | 230 | 9.217 | 5.479 | 230 | 0 | 11 | 0 |
| 南京工程交易系统配套工具软件采购 | 26 | 4.095 | 0.449 | 26 | 0 | 0 | 0 |
| 合计 | 461 | 28.868 | 10.204 | 461 | 0 | 12 | 0 |

五条任务均为 `completed`，Worker 退出码均为 `0`。轻量 PDF 解析将每页的可提取文本放进一个节点，这批条款记录数恰好等于页数。它们是 Worker 写入的页级草稿，不能当作已核验的独立条款数。本轮没有执行后续条款拆解或矩阵生成。

## 页内图片探查

使用 Worker 产出的页文本统计非空白字符；另只读检查 PDF 的图片 XObject（包括嵌套 Form 的图片资源），以及未命中图片资源的页面顶层内联图片。存在图片且非空白字符严格少于 50 记为疑似半扫描页。该启发式未命中任何页面，图片检查累计 6.211 秒。

- 上海：第 64 页有图片资源。
- 北京：第 133、143、156、157、159、160、163、174、182、185、202 页有图片资源。
- 含图片资源意味着可能有插图或扫描区域，也可能只是装饰资源；文字多的页面仍可能包含只存在于图里的要求，当前阈值不能排除这种漏读。未做 OCR 或人工逐图核实，未修改解析器。

复核数据：[逐文件 JSON](../artifacts/real_parse/parse-results.json) · [原始输出](../artifacts/real_parse/parse.log) · [空库迁移日志](../artifacts/real_parse/migration.log)。

## Phase 1 与真模型范围

[Phase 1 审计报告](../artifacts/Phase1_审计与黑盒验收报告.md) 已记录四项实跑结果。全量 `516 passed, 5 skipped`，定向 `18 passed, 1 skipped`；空库冷启动与解析 Worker 中断恢复通过。浏览器验收未全通过：关闭飞书时首页初始化曾被两个 HTTP 503 阻断，正式生成因模型缺配置未能验证数字点击溯源。另已实证跨系统 SLA 错配。本轮未把这些结果改记为通过，也未重新执行完整浏览器审计。

Phase 2 未启动。本轮真实 Chat 请求 0、真实 Embedding 请求 0，模型 Token 消耗为 0。前 20 条矩阵对照、真模型补数字硬拦截、正式生成及导出没有实测数据，不能据此判断模型是否补造数字。待个人百炼对话与向量连接可用后，优先只选南京 26 页原件，与上述三份知识文档进行靶向验收。

## Phase 2 cost controls

For the isolated real evaluation, set `APP_PHASE2_EVAL_MODE=true` before starting the API, or pass `evaluation_mode: true` when creating the matrix. The evaluation mode selects at most 20 clauses, prioritizing recognized performance/percentage metrics and technical categories, preserving order within equal priority. Ordinary product runs retain their normal selection and the token budget applies to both. Before a paid run, verify the plan's selected count. No Phase 2 model requests have been started.

Each Chat request sends `max_tokens` (default 4096; override with `BAILIAN_MAX_OUTPUT_TOKENS`). Matrix Chat receives at most five distinct candidate assets, one verbatim excerpt of up to 400 characters apiece, and up to 800 requirement characters. Deterministic comparison still sees the full local evidence; empty outcomes do not call Chat. Query embedding may still be required to determine that no candidate passed retrieval.

`MAX_TOKENS_PER_RUN` defaults to 80000. Matrix and Solution Run share this limit across their own Chat/Embedding calls. Admission uses UTF-8 input bytes, a framing allowance and the output cap. Provider-reported prompt/completion usage is reconciled after the response; unknown or in-flight costs are kept as unconfirmed reservations. On a matrix stop, completed rows and processing/usage totals are committed with status budget_exceeded. Solution Run reports TOKEN_BUDGET_EXCEEDED without automatic retry. This is a local per-run circuit breaker, not a provider-wide quota. Unreported provider-side costs cannot be measured exactly, and hard process loss between DB checkpoints can lose the most recent accounting.

## Real-provider preflight after personal configuration

`qwen3.8-max-0902` returned the expected JSON through BailianChatClient. Provider usage was 67 prompt tokens and 45 completion tokens. The configured `qwen3.7-text-embedding` request (1024 dimensions) returned HTTP 400. A diagnostic request confirmed the provider code `AllocationQuota.FreeTierOnly`: the model's free quota is exhausted while free-tier-only access is enforced. No embedding vector was returned and no embedding usage was reported. Phase 2 was not started. The model selection, account controls and local credentials were left unchanged.



## Phase 2 实测（南京）

运行范围为南京工程交易系统配套工具软件采购原件与三份固定版本的 TiDB 中文文档。调用真实百炼 Chat 和 Embedding，模型为 `qwen3.8-max-0902` 和 `qwen3.7-text-embedding-flash`。预检返回 1024 维，已报告 86 输入和 41 输出 Token。评测使用隔离数据库，矩阵运行最多 20 条。

默认思考设置下三份整篇资料抽取读超时。使用同一个模型、关闭思考与联网搜索后，每份只重试一次。原始文档逐字保留。下表中未确认预留是本地保守记账，不能当作服务商实际计费。

| 阶段 | 耗时（秒） | 请求数 | 输入 Token | 输出 Token | 未确认预留 | 结果 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 解析与拆解 | 0.588 | 0 | 0 | 0 | 0 | 26 条 |
| dr-secondary-cluster.md 首轮 | 61.661 | 1 | 0 | 0 | 26840 | Could not connect to Bailian: The read operation timed out |
| dr-secondary-cluster.md 抽取 | 34.033 | 1 | 0 | 0 | 25244 | failed / Could not connect to Bailian: The read operation timed out / 使用逐字原文补录索引 |
| tidb-monitoring-framework.md 首轮 | 61.496 | 1 | 0 | 0 | 11634 | Could not connect to Bailian: The read operation timed out |
| tidb-monitoring-framework.md 抽取 | 33.05 | 1 | 0 | 0 | 10038 | failed / Could not connect to Bailian: The read operation timed out / 使用逐字原文补录索引 |
| tidb-performance-tuning-config.md 首轮 | 61.012 | 1 | 0 | 0 | 38335 | Could not connect to Bailian: The read operation timed out |
| tidb-performance-tuning-config.md 抽取 | 32.93 | 1 | 0 | 0 | 36739 | failed / Could not connect to Bailian: The read operation timed out / 使用逐字原文补录索引 |
| 审核与向量入库 | 9.074 | 3 | 312 | 0 | 0 | 3 份资料索引 |
| 矩阵核验 | 177.109 | 46 | 17058 | 1115 | 18909 | {'total': 26, 'selected': 20, 'processed': 20, 'stop_reason': None, 'evaluation_mode': True} |
| 正式方案 | 29.461 | 5 | 4712 | 1229 | 20982 | failed / MODEL_TEMPORARILY_UNAVAILABLE |

合计（含预检）记录 62 次请求，已报告 22168 输入、2385 输出 Token。未确认预留 188721，最终用量以百炼账单为准。

四态实际分布 {'insufficient': 20}。模型核验状态 {'validated': 18, 'rejected': 2}。模型抽取结果若不可用，执行记录仍保留本地四态和证据缺口。

| 页 | 条款原文 | 四态判定 | 要求指标 | 证据及原文 quote | 命中文档 |
| ---: | --- | --- | --- | --- | --- |
| 1 | 工程交易系统配套工具软件信息化服务 <br>采购文件 <br> <br> <br> <br> <br> <br> <br> <br> <br> <br> <br>南京市公共资源交易中心 <br>2023年 9月 28日 | insufficient | [{"type": "duration", "value": "2023年"}, {"type": "duration", "value": "9月"}] | missing_value / 请根据你的工作负载需求，参考这些信息来优化 TiDB 设置<br>missing_value / &#124; [`tidb_analyze_column_options`](/system-variables.md#tidb_analyze_column_options-从-v830-版本开始引入) &#124; 收集所有列的统计信息，避免因缺少列统计信息而导致执行计划不优 | tidb-performance-tuning-config.md |
| 2 | 第一章  响应邀请 <br>  <br> <br>南京市公共资源交易中心就 工程交易系统配套工具软件信息化服务<br>（项目名称）进行 公开招标 （采购方式）采购，兹邀请符合资格条件的供<br>应商参与。 <br>一、项目基本情况 <br>1.项目名称：工程交易系统配套工具软件信息化服务 <br>2.项目预算：62.4 万元 <br>3.采购需求：详见采购文件第四章。 <br>4.合同履行期限：合同签订起至2024年12 月31日。 <br>二、申请人的资格要求 <br>1.具备《中华人民共和国政府采购法》第二十二条规定的条件。（供应商为<br>联合体的，联合体各方均须满足要求资格要求） <br>2.本项目的特定资格要求：无。 <br>3.本项目接受联合体报价。 <br>4.本项目不接受进口产品。 <br>三、获取采购文件 <br>1.获取时间：自本公告发布之日起至递交响应文件截止时间前 <br>2.获取方式：在南京市公共资源交易平台首页“通知”栏自行下载 <br>四、递交响应文件时间及地点 <br>1.递交响应文件开始时间：2023年10月20日 09:20 <br>2.递交响应文件截止时间：2023年10月20日 09:40 <br>3.递交响应文件地点：南京市江东中路265 号市公共资源交易中心2239室  <br>五、公告期限 <br>自本公告发布之日起五个工作日。 | insufficient | [{"type": "date", "value": "2024年12"}, {"type": "date", "value": "2023年10月20日"}, {"type": "duration", "value": "2024年"}, {"type": "duration", "value": "12 月"}, {"type": "duration", "value": "2023年"}, {"type": "duration", "value": "10月"}, {"type": "amount", "value": "62.4 万元"}] | missing_value / &#124; [`tidb_opt_enable_mpp_shared_cte_execution`](/system-variables.md#tidb_opt_enable_mpp_shared_cte_execution-从-v720-版本开始引入) &#124; 启用非递归[公共表表达式 (CTE)](/sql-statements/sql-statement-with.md) 下推至 TiFlash<br>missing_value / 这些设置有助于提升资源利用率，并减少写入高峰期的潜在瓶颈 | tidb-performance-tuning-config.md |
| 3 | 六、其他事宜 <br>1.供应商应提供下列资格证明材料： <br>（1）《供应商资格承诺函》 （供应商为联合体的，联合体各方均须提供 ）； <br>（2）供应商为联合体的，须提供联合体协议（参考格式详见附件）。 <br>2.有下述情形的供应商不得参加本次采购活动： <br>（1）单位负责人为同一人或者存在直接控股、管理关系的不同供应商； <br>（2）被“信用中国”网站（www.creditchina.gov.cn）、“中国政府采购<br>网”(www.ccgp.gov.cn)列入失信被执行人、重大税收违法案件当事人或政<br>府采购严重违法失信行为记录名单的供应商； <br>3.考察或答疑 <br>本项目不组织考察或答疑，供应商如对采购需求有疑问，请咨询交易中心联<br>系人。 <br>4.本项目不收取投标保证金。 <br>5.对本次采购提出询问，请按以下方式联系： <br>地址：南京市江东中路265号                <br>联系人：杨叶                       <br>联系电话：025-68505970              <br>6.有关本次采购的事项若有变动或修改，请及时关注“南京市公共资源交易<br>平台”发布的信息更正公告。 <br> <br>第二章  供应商须知 <br>一、采购文件 <br>1.采购文件组成 <br>1.1 采购文件由响应邀请、供应商须知、评审办法、采购需求、合同条款、<br>附件等组成。 | insufficient | [] | missing_value / 以下列举了一些常见的边缘场景： | tidb-performance-tuning-config.md |
| 4 | 1.2 采购的最小单位是包。采购数量及技术要求中未分包的，供应商对要求<br>提供的货物或服务不得部分响应；采购数量及技术要求中已经分包的，应当<br>以包为单位响应。 <br>2.采购文件的澄清修改 <br>交易中心对已发出的采购文件进行必要澄清或者修改的，将在原采购公告发<br>布媒体发布更正公告，澄清或者修改的内容为采购文件的组成部分。 <br>二、响应文件 <br>3.响应 <br>3.1 供应商应当对采购文件提出的要求和条件作出实质性响应。 <br>3.2 采购文件如果允许供应商提交备选方案的，供应商可以提交备选方案，<br>否则，不接受备选方案。 <br>3.3 供应商应逐一说明产品品牌、型号、产地、性能参数。 <br>4.响应文件的计量单位、货币、技术标准和编制 <br>4.1 供应商所使用的计量单位应为国家法定计量单位。 <br>4.2 供应商应使用人民币报价。 <br>4.3 供应商所使用的技术标准应遵循国家最新标准及规范。 <br>5.响应文件组成 <br>响应文件由商务部分、技术部分、价格部分，以及其他部分组成。 <br>5.1 响应文件的商务部分 <br>商务部分是证明供应商有资格参加采购活动投标和成交后有能力履行合同的<br>文件，这些文件应能满足采购的要求，包括但不限于下列文件，其中加“★”<br>项目不得有缺失或无效： <br>（1）★响应函（响应申请及声明）； <br>（2）★ 法定代表人授权委托书及委托代理人的身份证复印件； <br>（3）★《供应商资格承诺函》；  <br>（4）供应商认为需要提供的其他资格证明文件和商务资料。 <br>5.2.响应文件的技术部分 | insufficient | [] | missing_value / # eventual consistency：使用 redo log，提供上游灾难情况下的最终一致性<br>missing_value / # 单个 redo log 文件大小，单位 MiB，默认值 64，建议该值不超过 128 | dr-secondary-cluster.md |
| 5 | 5.2.1 技术部分是证明供应商提供的产品或服务是合格的，并符合采购文件<br>要求的证明文件，以及对报价表中的产品或服务的详细说明，这些文件可以<br>是文字资料、图纸和数据等。 <br>5.2.2 若技术性能无特殊说明，则按国家有关部门最新颁布的标准及规范为<br>准。 <br>5.2.3 提供的技术如与采购文件要求有不符之处，应逐条说明其差别之所在。 <br>5.2.4 响应文件应按照采购文件要求提供技术资料、文件和有关证明，其中<br>加“★”项目不得有缺失或无效。 <br>5.3 响应文件的价格部分 <br>5.3.1 供应商应对清单中的产品或服务分别报价，每一项产品或服务仅接受<br>一个价格。 <br>5.3.2 报价应包含货物设计、制造、包装、仓储、运输装缷、保险、安装、<br>调试、验收交付之前保管及保修期内备品备件、专用工具、伴随服务、技术<br>图纸资料、人员培训、支付给员工的工资和国家强制缴纳的社会保障资金，<br>以及供应商认为需要的其他费用。 <br>5.3.3 供应商的任何错漏、优惠、竞争性报价不得作为减轻责任、减少服务、<br>增加费用、降低质量的理由。 <br>5.4.响应文件的其他部分 <br>供应商认为需要提供的其他相关文件。 <br>6.响应文件有效期 <br>6.1 自递交响应文件截止时间起六十日内有效。 <br>6.2 特殊情况下，在原有效期截止之前，交易中心可要求供应商同意延长有<br>效期，这种要求与答复均以书面形式提交。 <br>7.响应文件递交 <br>供应商应将响应文件密封递交，未密封的将被拒收。 <br>8.响应文件的修改和撤回 <br>递交响应文件截止时间前，供应商可以撤回或修改其所递交的响应文件；截 | insufficient | [] | missing_value / > 本文中的优化技术有助于在 TiDB 中实现最佳性能<br>missing_value / 本文中的部分优化技术使用了实验特性，并已进行相应标记 | tidb-performance-tuning-config.md |
| 6 | 止时间后，供应商不得撤回或修改其所递交的响应文件。 <br>三、开标、评审与确定成交供应商 <br>9.开标 <br>9.1 交易中心在本文件规定的递交响应文件截止时间和地点组织开标（磋商<br>、谈判除外）。 <br>9.2 供应商授权代表携带身份证参加开标会，不参加视同认可开标结果。 <br>9.3 递交响应文件的供应商不足三家的按以下方式处理： <br>（1）只有两家供应商递交响应文件的，评审小组将与递交响应文件的供应<br>商进行竞争性谈判或磋商，按照第三章评审办法评审确定成交供应商，或重<br>新组织采购； <br>（2）只有一家供应商递交响应文件的，将视情与该供应商进行单一来源协<br>商或重新组织采购。 <br>10.评审 <br>10.1 评审组织 <br>10.1.1评审由交易中心组建的评审小组负责，评审小组履行下列职责： <br>（1）审查响应文件是否符合采购文件的商务、技术等实质性要求； <br>（2）要求供应商人对响应文件中有关内容作出澄清或者说明； <br>（3）对响应文件进行比较和评价； <br>（4）确定成交供应商，编写评审报告。 <br>10.2 评审程序 <br>10.2.1 供应商资格审查 <br>评审小组依据采购文件规定对供应商进行资格审查。 <br>有下列情形之一的，资格审查时按照无效报价处理： <br>（1）不具备采购文件规定的资格条件；  <br>（2）属于第一章响应邀请中不得参加本次采购活动的供应商。 <br>10.2.2 响应文件的符合性审查 <br>10.2.2.1评审小组按采购文件的规定，对响应文件的完整性和对采购文件的 | insufficient | [] | missing_value / - 如果部署全新的 Primary Cluster 和 TiCDC 组件，则可以使用以下 TiUP 部署模版，并按照需要修改配置参数：<br>missing_value / * 挂载 NFS 盘（如 NAS）到 br、TiKV 和 TiCDC 实例节点，使用 POSIX 文件系统接口将备份数据写入对应的 NFS 目录中 | dr-secondary-cluster.md |
| 7 | 响应程度进行审查，以确定是否对响应文件的实质性要求作出响应。 <br>10.2.2.2 实质性要求是指本采购文件中带“★”的内容。 <br>10.2.2.3 如果响应文件实质上没有响应采购文件的要求，评审小组将予以<br>拒绝。 <br>10.2.2.4 有下列情形之一的，在符合性审查时按照无效报价处理： <br>（1）未按照采购文件要求签章； <br>（2）报价超出采购预算或者最高限价； <br>（3）不同供应商的响应文件由同一单位或者个人编制； <br>（4）不同供应商委托同一单位或者个人办理响应事宜； <br>（5）不同供应商的响应文件载明的项目管理成员为同一人； <br>（6）不同供应商的响应文件异常一致或者报价呈规律性差异； <br>（7）响应文件含有交易中心不能接受的附加条件； <br>（8）评审小组认为供应商人的报价明显低于其他通过符合性审查供应商的<br>报价，有可能影响产品或服务质量或者不能诚信履约的，且未在合理的时间<br>内提供书面说明或相关证明材料，不能证明其报价合理性的。 <br>10.2.2.5 通过资格审查或符合性审查的供应商不足三家的，按以下方式处<br>理： <br>（1）只有两家的，继续评审或予以废标； <br>（2）只有一家的，与该供应商进行单一来源协商或予以废标。 <br>10.2.3 有下列情形之一的予以废标，并将废标原因通知所有供应商： <br>（1）所有供应商均未通过资格审查或符合性审查； <br>（2）所有供应商对采购文件均未作实质性响应； <br>（3）所有供应商的报价均超过了采购预算或最高限价。 <br>10.2.4 响应文件的进一步评审 <br>10.2.4.1 评审小组对通过符合性审查的响应文件进行进一步评审，如有计算<br>或累加上的算术错误，将按以下原则予以修正： <br>（1）用数字表示的金额和用文字表示的金额不一致时，以文字表示的金额 | insufficient | [] | missing_value / summary: 了解如何使用 TiCDC 构建主备集群进行容灾<br>missing_value / 使用主、备数据库进行容灾是一种常用的容灾方式 | dr-secondary-cluster.md |
| 8 | 为准，修正数字表示的金额； <br>（2）单价与数量的乘积和总价不一致时，以单价为准修正总价。只有在评<br>审小组认为单价有明显的小数点错误时，才能以总价为准，并修改单价。 <br>10.2.4.2 评审小组按上述原则修正后的价格对供应商具有约束力，如果供<br>应商不接受修正后的价格，则其响应文件将被拒绝。 <br>10.2.4.3 评审小组可以对响应文件中不构成重大偏离的、微小的不一致或<br>不规则的地方进行修正，但这些修正不能影响任何供应商的排名。 <br>10.2.4.4 供应商应根据评审小组要求，对响应文件中含义不明确、同类问<br>题表述不一致或者有明显文字和计算错误的内容作出必要澄清、说明或者补<br>正，但不得超出响应文件的范围或者改变响应文件的实质性内容。 <br>10.2.4.5 评审小组按照采购文件规定的评审方法和标准，对通过资格审查<br>和符合性审查的响应文件进行商务和技术评估，综合比较与评价。 <br>采用竞争性谈判或磋商方式采购的，评审小组分别与每家供应商进行谈判或<br>磋商，供应商根据谈判或磋商情况，在评审小组规定的时间内提供经授权代<br>理人签字确认的最终报价。 <br>10.3 评审方法和标准 <br>本项目采用综合评分法，评审办法详见第三章。 <br>11.确定成交供应商 <br>11.1 评审小组在综合比较与评价后，按照得分高低对供应商进行排序。得<br>分相同的，按报价由低到高排序；得分且报价相同的，按照递交响应文件的<br>先后排序。 <br>11.2 评审小组确定排名第一的供应商为成交供应商，并在“南京市公共资<br>源交易平台”上公告。公告期限为一个工作日。 <br>四、签订合同 <br>12.签订合同 <br>12.1 自成交公告发出之日起三十日内，交易中心按照采购文件和成交供应<br>商响应文件与成交供应商签订书面合同。 | insufficient | [] | missing_value / &#124; 当存在多个索引选项时，调大该变量的值后，优化器更倾向于选择能优化 `ORDER BY` 和 `Limit` 算子的索引<br>missing_value / &#124; 该设置以牺牲线性一致性 (Linearizability)为代价，仅保证因果一致性，不适用于要求严格线性一致性的场景 | tidb-performance-tuning-config.md |
| 9 | 12.2 成交供应商拒绝签订合同，或因不可抗力或者自身原因不能履行采购<br>合同的，交易中心可以按照供应商得分排序，依序确定成交供应商，也可以<br>重新开展采购活动。成交供应商无故不签订合同的，将被拒绝参加交易中心<br>的所有采购活动。 <br>12.3 采购合同履行过程中，交易中心需追加与合同标的相同货物或服务，<br>且追加金额不超过原合同金额的百分之十的，在不改变合同其他条款的前提<br>下，可以与供应商协商签订补充合同。 <br>五、投诉和诚实信用 <br>13.投诉 <br>13.1 供应商认为采购文件、采购过程和采购结果使自己的合法权益受到损<br>害的，可以分别在采购公告、采购结果公告发布之日起三个工作日内，向交<br>易中心提出书面投诉。超出规定期限的投诉、未参加采购活动的供应商或不<br>能证明其权益受到损害的供应商的投诉不予受理。 <br>13.2 供应商在有效投诉期内，应当一次性提出针对同一环节的投诉。 <br>14.诚实信用 <br>14.1 供应商之间不得相互串通报价，不得妨碍其他供应商的公平竞争，不<br>得损害交易中心和其他供应商的合法权益。 <br>18.2 供应商不得以向交易中心工作人员行贿或者采取其他不正当手段谋取<br>成交。 <br>14.3 供应商提出书面投诉必须有理、有据，并对投诉内容的真实性负责。<br>不得虚假和恶意投诉，不得通过捏造事实、伪造证明材料等方式提出投诉、<br>干扰采购活动正常进行。 <br>14.4 供应商不得虚假承诺，否则，按照提供虚假材料谋取成交处理。 | insufficient | [] | missing_value / 注意需要在区域 1 或者区域 2 中准备独立的服务器部署 MinIO<br>missing_value / 当 TiDB 主集群所遭遇的灾难解决后，或者主集群暂时不能恢复，此时 TiDB 集群是脆弱的，只有一个备用集群临时作为新的主集群提供服务 | dr-secondary-cluster.md |
| 10 | 第三章  评审办法 <br> <br> <br>序号 评分因素 评分标准 分值 <br>1 价格 <br>采用低价优先法计算，即满足采购<br>文件要求且价格最低的报价为评审基准价，其价格分为<br>满分。 <br>其他供应商的价格分统一按照下列公式计算: <br>报价得分=(评审基准价/报价)×10（小数点保留两位） <br>10 <br>2 技术 <br>系统演示 <br>供应商结合采购文件“第四章 <br>采购需求”相关内容提供系统现场演示（自行携带演示<br>设备，演示时间不超过10分钟）。 <br>1、具体演示内容如下： <br>①功能模块：具备诚信库（主体库）同步、流程引导式<br>、文件导入、浏览招标信息、诚信库（主体库）信息挑<br>选、项目量清单导入、技术标导入及制作、标书签章、<br>生成文件等功能。 <br>②业务模块：满足房建市政类项目招标投标文件制作，<br>能够生成的文件模版包括但不限于公开招标和邀请招标<br>的以下类型：（1）服务类（全过程咨询、渣土处置、<br>监理、勘察、设计等）；（2）施工类（综合评分法、<br>合理低价法、经评审的最低价法、二阶段开评标）；（<br>3）工程总承包（二阶段开评标）；（4）地铁（监理、<br>施工二阶段开评标）等全流程交易环节。 <br>以上每项内容采用类似真实系统(已开发的同类系统或<br>原型系统)演示的：（1）项目需求理解准确、系统界面<br>友好、功能齐全的，得22.5分；（2）项目需求理解较<br>准确、系统界面较友好、功能较齐全的，得15分；（3<br>）项目需求理解基本准确、系统界面基本友好、功能基<br>本齐全的，得7.5分；（4）项目需求理解不准确、系统<br>界面不友好、功能不齐全的或未提供演示的，不得分。 <br>45 | insufficient | [] | missing_value / 但在实际调优过程中，通常需要在多个因素之间进行权衡，不存在满足所有性能需求的单一解决方案<br>missing_value / 默认的配置优先考虑稳定性而非性能 | tidb-performance-tuning-config.md |
| 11 | 3.1 <br>服务 <br>技术培训方案 <br>根据供应商提供的本项目技术培训方案（项目培训基本<br>要求、培训体系、培训方式、人员培训计划及师资配备<br>等）进行综合评分：（1）方案内容完整，体系完善，<br>科学合理，针对性强的，得15分；（2）方案内容较完<br>整，体系较完善，较为科学合理，针对性较强的，得10<br>分；（3）方案内容基本完整，体系基本完善，基本合<br>理，有一定针对性的，得5分；（4）方案内容不完整，<br>体系不完善，不合理，不具备针对性或未提供方案的，<br>不得分。 <br>15 <br>3.2 <br>售后服务方案 <br>根据供应商提供的本项目售后服务方案（包含组织体系<br>、响应及维护体系、应急处理程序、保障措施等）进行<br>综合评分：（1）方案内容完整，体系完善，科学合理<br>，针对性强的，得15分；（2）方案内容较完整，体系<br>较完善，较为科学合理，针对性较强的，得10分；（3<br>）方案内容基本完整，体系基本完善，基本合理，有一<br>定针对性的，得5分；（4）方案内容不完整，体系不完<br>善，不合理，不具备针对性或未提供方案的，不得分。 <br>15 <br>4 业绩 <br>供应商（联合体投标的，联合体成员任意一方提供）<br>具有同类项目案例，每提供一个<br>案例得5分，最高得15分。需提供项目合同关键页，合<br>同应能反映相关内容。 <br>15 <br>合计  100分 <br>说明：除评分标准中另有说明外，所有认证、证明和业绩均以有效的证明文件的复印<br>件为依据。 | insufficient | [] | missing_value / 观看培训视频可快速了解监控与报警系统的体系、数据流转方式、系统管理方法和常用监控指标<br>missing_value / TiDB 使用开源时序数据库 [Prometheus](https://prometheus.io) 作为监控和性能指标信息存储方案，使用 [Grafana](https://grafana.com/grafana) 作为可视化组件进行展示，并提供内置的 [TiDB Dashboard](/dashboard/dashboard-intro.md) 图形化界面，用于监控及诊断 TiDB 集群 | tidb-monitoring-framework.md |
| 12 | 第四章  采购需求 <br>一、项目背景  <br>1.建设目标 <br>本项目采购房建市政工程网上招投标系统文件制作工具服务供应商，保障交<br>易中心房建市政类项目网上交易顺利开展。 <br>2.项目建设遵循标准 <br>本项目实施满足《中华人民共和国招标投标法》《中华人民共和国招标投标<br>法实施条例》《电子招标投标办法》《房屋建筑和市政基础设施项目工程总<br>承包管理办法》《江苏省招标投标条例》《江苏省房屋建筑和市政基础设施<br>项目工程总承包招标投标导则》《省住房和城乡建设厅关于改革和完善房屋<br>建筑和市政基础设施工程招标投标制度的实施意见》等国家、江苏省、南京<br>市文件的相关要求，遵循国家、行业及地方现行的规范和标准要求。 <br> <br>二、服务内容及要求 <br>招标文件及投标文件制作工具及维护服务 <br>1.招标文件及投标文件制作工具功能要求：  <br>1.1 诚信库（主体库）同步 <br>通过与交易系统对接，为市场主体提供诚信库（主体库）同步功能，投标人<br>可通过授权的方式，使用投标文件制作工具获取投标人在当地诚信库的所有<br>数据。 <br>同时，在投标文件编制完成后，如投标人有诚信库（主体库）数据更新，则<br>可以通过同步功能，完成信息的更新。 <br>1.2 流程引导式 <br>投标文件制作软件使用流程引导方式展现文件制作过程，按步推进引导投标<br>人进行投标文件制作。 <br>1.3 文件导入 <br>1.3.1 招标文件导入 <br>投标人可将符合格式的招标文件导入到软件中，系统根据招标文件要求，生<br>成对应可视的投标文件制作模板。 | insufficient | [] | missing_value / - [TiDB 软件和硬件环境需求](/hardware-and-software-requirements.md)<br>missing_value / 在主备集群容灾场景中，将备用集群作为只读集群来运行一些延迟不敏感的查询是常见的需求，TiDB 主备集群容灾方案也提供了这种功能 | dr-secondary-cluster.md |
| 13 | 1.3.2 答疑文件导入 <br>投标人可将符合格式的答疑文件导入到软件中，根据需要选择是否重做相关<br>的标书内容。 <br>1.4 制作须知 <br>投标文件制作工具中展示各类常见的操作问题、CA问题，并将相关问题关联<br>到操作视频，投标人可直接跳转至课堂观看操作视频。 <br>1.5 浏览招标信息 <br>提供招标文件信息浏览功能，投标人可查看招标基本信息、当前投标项目存<br>放路径、招标正文、招标其他材料、图纸，以pdf 控件形式展示正文内容，<br>可进行答疑导入、项目量清单导出。 <br>1.6 诚信库（主体库）信息挑选 <br>投标人通过交易系统同步诚信库（主体库）信息，获取单位信息，选择身份<br>后确认信息同步，投标人获取诚信库（主体库）信息后进行网上挑选，成功<br>选择后将已选的信息自动在投标文件中生成。 <br>1.7 项目量清单导入 <br>软件需支持项目量清单导入功能，在投标人导入清单封面扫描文件、总说明<br>文件和项目量清单文件后，转化项目量清单，将三类文件合并成完整的一份<br>项目量清单pdf文件，并支持项目量清单浏览查阅功能。 <br>1.8 导入文档 <br>1.8.1Html页面 <br>以html页面形式展现投标文件需填写的内容，以节点形式展现投标文件各<br>部分完成情况，已填和未填用不同颜色进行区分。 <br>1.8.2Word导入 <br>按照招标文件中配置投标文件文档格式为word型，在投标文件制作过程中<br>采用word导入形式进行制作，对于需要修改部分可直接对word文件进行修<br>改。 <br>1.8.3 清单、分项报价表 <br>提供清单、分项报价表制作功能，根据招标文件中设置的清单内容进行展示，<br>支持图片和word文档上传。 <br>1.8.4 开标一览表 <br>开标一览表中的项目信息自动从招标文件中获取且无法编辑修改，开标一览<br>表中各项唱标内容配置由招标文件决定，投标人根据招标文件要求填写开标<br>一览表中信息。 <br>1.8.5 联合体协议书 | insufficient | [] | missing_value / 但在实际调优过程中，通常需要在多个因素之间进行权衡，不存在满足所有性能需求的单一解决方案<br>missing_value / 要实现 TiDB 的最佳性能，需要仔细调整各项设置 | tidb-performance-tuning-config.md |
| 14 | 投标人可主动选择是否需要填写联合协议书，投标人可选择下载招标文件中<br>提供的联合体协议书模板，并以图片形式上传联合体协议书。 <br>1.8.6 技术标导入及制作 <br>1.8.6.1横向技术标 <br>横向评审技术标根据招标文件中各项技术标的评分点，支持投标人导入技术<br>标文档，每个技术标子节点必须导入一份非图纸文件并提供相关提示语，导<br>入完成后可查看导入的文件内容信息。 <br>1.8.6.2非横向技术标 <br>对于存在非横向技术标的招标文件，支持投标人进行对应的非横向技术标制<br>作，投标人可按照技术标节点查看对应的内容，针对每个评分点，投标人在<br>完成文档导入后完成非横向技术标制作。 <br>1.9 标书签章 <br>支持投标人批量转换功能，将所有的节点转为pdf 格式，支持投标人对投标<br>文件进行批量签章操作，可使用CA进行签章。 <br>1.10预览标书 <br>所有节点转换完签章成后，将所有内容进行合并处理，最终生成pdf 格式的<br>投标文件，投标人需要导出PDF 文件，查看已生成投标文件中各项内容。 <br>1.11生成文件 <br>投标人加密后，确认唱标信息并进行标书解密，系统自动生成一份加密文件<br>和一份非加密文件并保存在指定路径，支持双信封模式生成投标文件。 <br> <br>2.服务期内供应商提供所投系统维护服务。 <br>2.1 服务内容包括：满足房建市政类项目招标投标文件制作，能够生成的文<br>件模版包括但不限于公开招标和邀请招标的以下类型：（1）服务类（全过<br>程咨询、渣土处置、监理、勘察、设计等）；（2）施工类（综合评分法、<br>合理低价法、经评审的最低价法、二阶段开评标）；（3）工程总承包（二<br>阶段开评标）；（4）地铁（监理、施工二阶段开评标）。系统使用指导，<br>对系统进行必须的修订和微调，对系统隐含的错误进行纠正。 <br>服务方式包括：电话解答，远程维护，在交易中心派驻1 人现场服务，驻场<br>人员具体名单需报中心备案并保证驻场人员的稳定。如确需调整的，应提前<br>1 个月告知中心更换人员名单并报中心备案。 <br>2.2 提供南京市公共资源交易网上招投标系统招投标文件制作工具维护服务，<br>包括软件本身的数据整理、与系统软件适配的调整，确保系统满足基本使用<br>需求。 | insufficient | [{"type": "duration", "value": "1 个月"}] | missing_value / 部署 TiCDC 组件需要注意的是，Secondary Cluster 和 TiCDC 需要在一起部署和管理，并且它们之间的网络需要能够连通<br>missing_value / - 如果需要在已有的 Primary Cluster 上部署 TiCDC，请参考[部署 TiCDC 组件](/ticdc/deploy-ticdc.md#使用-tiup-在原有-tidb-集群上新增或扩容-ticdc-组件) | dr-secondary-cluster.md |
| 15 | 2.2 工作时间：法定工作日9:00-17:30。服务响应时间：提供7*24小时热<br>线服务。服务期内，对采购人提出的合理服务要求须即时进行电话、邮件及<br>远程网络支持，并在1 小时内到场服务。 <br>2.3 根据中心要求提供系统培训，提供培训讲师、培训资料，费用包含在本<br>次报价中。 <br>2.4 负责诊断软件各种故障，协调并解决软件系统日常运行管理过程中出现<br>的各类问题。及时处理中心提出的故障报告单，一般故障24小时内恢复解<br>决，影响交易进程的紧急故障2 小时内恢复解决，及时出具故障分析报告。 <br>2.5 及时提供软件的补丁升级，补丁升级包括对已有的软件功能的维护、缺<br>陷的修正，根据中心需要对软件进行个别的、小规模的修改。 <br>2.6 遇有重大活动需要确保软件正常运行的，中心提前通知，供应商需做好<br>配合工作，在活动期间提供人员保障及技术支持。 <br>2.7 因第三方提供设备或软件引起的故障，有责任及时报告中心，在第三方<br>修复设备或软件时提供必要的配合，但第三方提供设备或软件本身的修复，<br>不在供应商的服务范围内。 <br>2.8 根据中心要求，提供对系统管理员的培训、使用人员的操作培训，每年<br>向中心提供一本系统使用维护操作手册，并及时修改完善。 <br>2.9 接受中心统一的信息安全管理，配合信息安全检查工作，相关费用由供<br>应商承担。 <br>2.10不得开展不正当竞争，不扰乱市场公平竞争环境。保证不在产品中设置<br>门槛排斥限制潜在投标人参与项目招投标，或非法干预项目招投标。 <br>2.11不得利用工具软件开展任何商业行为。 <br> <br>三、实施要求 <br>1.质量保证 <br>供应商提供的服务必须全部达到采购人各项要求，国家或行业有规定的，还<br>要符合相应规定。 <br>2.权利保证 <br>供应商应保证为采购人提供服务任何一部分时不受第三方提出侵犯其专利权、<br>版权、商标权或其他权利的起诉。一旦出现侵权，供应商应承担全部责任。 <br>3.考核要求 <br>供应商应按中心要求的时间节点完成软件完善需求，如未按期完成软件完善<br>需求，延期15天以上，影响中心日常工作的，每份需求扣除2000元。 | insufficient | [{"type": "duration", "value": "15天"}, {"type": "amount", "value": "2000元"}] | missing_value / - 常见工作负载的最佳实践<br>missing_value / 请根据你的工作负载需求，参考这些信息来优化 TiDB 设置 | tidb-performance-tuning-config.md |
| 16 | 供应商应按中心要求的时间节点完成故障排查及处理，未及时完成故障处理<br>及回复，影响日常工作的，每次扣除2000元；对中心造成一定影响，致使<br>其他相关工作无法开展的，每次扣除5000元；给当事人造成影响，致使其<br>无法正常完成交易活动的，每次扣除10000元。因供应商原因引起的纠纷、<br>投诉或造成的损失，由供应商承担全部责任。 <br>供应商驻场维护工作人员需遵守中心各项信息化管理规定及《南京市公共资<br>源交易信息安全八项规定》。如违反相关管理规定，每次扣除2000元。 <br>供应商驻场维护工作人员在服务期间遭用户投诉经查实，每次扣除 2000 元。 <br>供应商在服务期间利用投入本项目的工程交易系统配套工具软件开展商业行<br>为的，一经发现每次扣除10000元，超过3 次的，采购人有权解除合同，不<br>予支付合同款项，并追究相关责任。 <br>供应商应注意资料和技术的保密。不得将接触到的任何资料数据、技术泄露<br>给第三方，工作中如泄露系统数据，因该泄露造成严重后果的，扣除合同总<br>价的20%，触犯刑律的，由司法机关处理。 <br>如供应商技术人员因项目运维需要利用相关设备或账号密码，需提前向中心<br>提出书面申请，经同意后方可使用，并做好相关的操作记录，使用完成后供<br>应商须及时告知中心专职工作人员进行关闭或修改调整。 <br>4.对接要求 <br>根据采购人要求，供应商提供的工具须满足与工程交易系统的对接要求。 <br>5.项目服务团队要求 <br>供应商投入本项目的服务团队至少包括项目负责人1人、驻场维护人员1人<br>及后台支撑团队。 <br> <br>四、服务时间及地点 <br>服务时间：服务期限为合同签订起至2024年12 月31日。合同签订后5 个<br>工作日内，供应商提供完整文件制作工具并完成上线 后，提供系统维护服务。<br>合同期满后，采购人有权根据供应商履约情况决定是否续签服务合同或另行<br>采购。 <br>服务地点：采购人指定地点。 | insufficient | [{"type": "date", "value": "2024年12"}, {"type": "duration", "value": "2024年"}, {"type": "duration", "value": "12 月"}, {"type": "amount", "value": "2000元"}, {"type": "amount", "value": "5000元"}, {"type": "amount", "value": "10000元"}, {"type": "amount", "value": "2000 元"}, {"type": "percentage", "value": "20%"}] | missing_value / summary: 了解如何通过配置关键参数和处理特殊场景来优化 TiDB 性能<br>missing_value / 但在实际调优过程中，通常需要在多个因素之间进行权衡，不存在满足所有性能需求的单一解决方案 | tidb-performance-tuning-config.md |
| 17 | 五、付款条件 <br>合同签订后支付合同总价的60%，扣除考核款项后于2024年10 月31日前支<br>付剩余尾款。供应商应在采购人每次付款前提供正式发票。 <br> <br>特别说明： <br>采购文件“第四章采购需求”所有内容均为实质性要求，不接受负偏离，供<br>应商须提供“完全响应承诺书”（参考格式详见采购文件-附件），否则视<br>为无效报价。 | insufficient | [{"type": "date", "value": "2024年10"}, {"type": "duration", "value": "2024年"}, {"type": "duration", "value": "10 月"}, {"type": "percentage", "value": "60%"}] | missing_value / - [`44389:ON`](/optimizer-fix-controls.md#44389-从-v653-和-v720-版本开始引入)：对形如 `c = 10 and (a = 'xx' or (a = 'kk' and b = 1))` 的过滤条件，尝试为 `IndexRangeScan` 更加完整地构造扫描范围，即 `range`<br>missing_value / 当满足以下条件时，可以考虑将该变量切换为 `PARALLEL` 或 `PARALLEL-FAST`，以获得潜在的性能提升： | tidb-performance-tuning-config.md |
| 19 | 1.乙方应在<br>合同签订后5个工作日内，提供完整工程交易系统配套工具软件并完成上线<br>后，提供维护服务。 <br>2.验收标准：按行业通行标准和乙方响应文件承诺的标准。 <br>第八条 履约保证金 <br>1.成交供应商无需缴纳履约保证金。 <br>第九条 合同款支付 <br>1.本合同项下所有款项均以人民币支付。 <br>2.付款条件：合同签订后支付合同总价的60%，扣除考核款项后于2024<br>年10月31日前支付剩余尾款。供应商应在采购人每次付款前提供正式发票。 <br>3.甲方收到乙方开具的发票后十五个工作日内支付相应款项。 <br>第十条 违约责任 <br>1.甲方无正当理由拒收服务、拒付服务款的，甲方向乙方偿付合同总价<br>的 5  %违约金。 <br>2.甲方未按合同规定的期限向乙方支付服务款的，每逾期1天甲方向乙方<br>偿付欠款总额的  5   ‰滞纳金，但累计滞纳金总额不超过欠款总额的  5  % 。 <br>3.如乙方不能交付服务的，甲方有权扣留全部履约保证金；同时乙方应<br>向甲方支付合同总价  5   %的违约金。 <br>4.乙方逾期交付的，每逾期1天，乙方向甲方偿付合同总额的   5  <br>‰的滞纳金。如乙方逾期交付达   10  <br>天，甲方有权解除合同，解除合同的通知自到达乙方时生效。 <br>5.乙方所交付的服务不符合合同规定的，甲方有权拒收。甲方拒收的，<br>乙方应向甲方支付合同总款  5 %的违约金。 <br>6.在乙方承诺的或国家规定的质量保证期内（取两者中最长的期限），<br>如经乙方  2  <br>次整改仍不能达到合同约定的质量标准，乙方应退回全部合同价款，并按本<br>条第3款处理，同时，乙方还须赔偿甲方因此遭受的损失。 <br>7.乙方未按本合同的规定和服务承诺提供伴随服务/售后服务的，应按合<br>同总价款的 5  %向甲方承担违约责任。 <br>8.乙方在承担上述4-<br>7款一项或多项违约责任后，仍应继续履行合同规定的义务（甲方解除合同<br>的除外）。甲方未能及时追究乙方的任何一项违约责任并不表明甲方放弃追<br>究乙方该项或其他违约责任。 <br>9.乙方响应属虚假承诺，或经权威部门检测提供的服务不能满足响应文<br>件要求，或是由于乙方的过错造成合同无法继续履行的，乙方履约保证金不<br>予退还外，还应向甲方支付不少于合同总价  30   %赔偿金。 <br>第十一条 合同的变更和终止 | insufficient | [{"type": "duration", "value": "5个工作日"}, {"type": "duration", "value": "2024\n年"}, {"type": "duration", "value": "10月"}, {"type": "duration", "value": "1天"}, {"type": "duration", "value": "10  \n天"}, {"type": "percentage", "value": "60%"}, {"type": "percentage", "value": "5  %"}, {"type": "percentage", "value": "5   %"}, {"type": "percentage", "value": "5 %"}, {"type": "percentage", "value": "30   %"}] | missing_value / - 常见工作负载的最佳实践<br>missing_value / 请根据你的工作负载需求，参考这些信息来优化 TiDB 设置 | tidb-performance-tuning-config.md |
| 22 | 附件2：《法定代表人授权委托书》 <br> <br>法定代表人授权委托书 <br>南京市公共资源交易中心： <br>    本授权委托书声明：注册于                                   （供应商住址）<br>的                 （供应商名称）法定代表人               （法定代表人姓名、职<br>务）代表本公司授权在下面签字的             （委托代理人姓名、职务）为本公司的<br>合法代理人，就贵方的 工程交易系统配套工具软件信息化服务 （项目名称）采购活动，<br>以本公司名义处理一切与之有关的事务。 <br>       <br>法定代表人签字：                      <br>    委托代理人签字：                      <br>日     期：     年    月    日 | insufficient | [] | missing_value / &#124; [`tidb_opt_enable_mpp_shared_cte_execution`](/system-variables.md#tidb_opt_enable_mpp_shared_cte_execution-从-v720-版本开始引入) &#124; 启用非递归[公共表表达式 (CTE)](/sql-statements/sql-statement-with.md) 下推至 TiFlash<br>missing_value / 这些设置有助于提升资源利用率，并减少写入高峰期的潜在瓶颈 | tidb-performance-tuning-config.md |
| 25 | 附件5：《实质性要求完全响应承诺书》（参考格式） <br>实质性要求完全响应承诺书 <br>南京市公共资源交易中心： <br>                            （供应商名称）承诺： <br>我公司完全响应  工程交易系统配套工具软件信息化服务  （项目名称）<br>采购文件“第四章采购需求”中所有“实质性要求”。 <br>我公司对上述承诺的真实性负责，如有虚假，将依法承担相应责任。 <br> <br>供应商名称（盖章）：                                                   <br>                                                                                           日    期：______年___月___日 | insufficient | [] | missing_value / 请根据你的工作负载需求，参考这些信息来优化 TiDB 设置<br>missing_value / &#124; [`tidb_opt_enable_mpp_shared_cte_execution`](/system-variables.md#tidb_opt_enable_mpp_shared_cte_execution-从-v720-版本开始引入) &#124; 启用非递归[公共表表达式 (CTE)](/sql-statements/sql-statement-with.md) 下推至 TiFlash | tidb-performance-tuning-config.md |

表内最多展示每条的前两段对照原文。完整矩阵见 [JSON](../artifacts/phase2_real/matrix_raw.json) 和 [CSV](../artifacts/phase2_real/response_matrix.csv)。

实测记录 26 条模型核验调用，捕获 0 次数值不一致触发的修复反馈。未捕获此类反馈时，不能据此证明模型在未测样本中不会补数字。
逐次提示摘录、响应、错误和修复反馈见 [模型轨迹](../artifacts/phase2_real/matrix_model_trace.jsonl)。

本地评测执行者通过产品审核入口记录 {'needs_evidence': 20}。公开 TiDB 产品资料不作为采购投标方的交付能力承诺。
正式方案队列状态、可信判定及可用结果见 [方案结果](../artifacts/phase2_real/solution_result.json)。

两次正式方案结果均为 failed。第一次到达证据核验，撞到 60 秒整体时限，返回 VERIFIER_UNAVAILABLE。按同一 run 重试一次，并将单次输出上限缩至 1500 Token，仍在检索意图调用发生读取超时。报告表中方案耗时是最后一次耗时，两次累计用量均已计入该行；首轮耗时和错误可在方案结果 JSON 的 first_attempt 查看。没有可交付的正式方案，CSV 为真实矩阵导出。

对矩阵保存的全部 298 段证据逐段复核，均能在对应官方原件中找到逐字字符串，SHA-256 全部一致。20 条结果均为 insufficient，评测执行者在本地审核入口全部标记为待补证据。此次公开产品资料没有提供可用于批准的投标方履约证据。


## 2026-11-27 至 2026-11-28 修复复测

本节覆盖上文的历史运行状态。复测在新建的 PostgreSQL 数据库完成 Alembic 迁移，使用回环 FastAPI、真实持久任务、独立上传与输出目录，关闭飞书和公开情报。Chat 为 `qwen3.8-max-0902`，Embedding 为 `qwen3.7-text-embedding-flash`。正式请求未使用 Mock 或 Stub。

### 修复与核查结果

- **抽取与方案时限**。能力资料按 Markdown 标题和换行切为不超过 2,000 字符的连续原文片段，按块调用模型，审核后按块向量化，矩阵只在关联原文片段中核对摘录。单一经验资产仍沿用一份来源对应一条资产，经验入口限制为首块。本轮实测覆盖能力入库。百炼 Chat 默认单次读取 90 秒，正式方案默认 180 秒，矩阵单条最长 35 秒。Qwen 3.8 默认关闭思考和联网搜索，正式方案直接检索用户问题，省去额外的模型意图请求。
- **原来两条 rejected**。南京第 12 页首次返回空摘录，自愈请求超时。第 13 页请求撞到原 12 秒限制。此次允许有明确决策的无摘录回答，对应判定保持保守。复测第 12 页为 `no_evidence` 且没调用矩阵 LLM，第 13 页为 `insufficient` 且模型输出校验通过。
- **相关性和日期**。南京第 1 页封面与第 22 页授权委托书都在检索前退出，候选数为 0，两页无核验 LLM 调用。封面落款保留为 `date`，未产生 `duration`。两页的实际解析记录见 [行政页检查](../artifacts/phase2_fix/admin_pages.json)。
- **首页降级**。关闭飞书后，专家协作列表与多维表格同步状态均返回 HTTP 200。真实 Chrome 登录、首页初始化及南京矩阵详情无 HTTP 5xx、无页面异常。登录前的 `/api/v1/me` 返回 HTTP 401，Chrome 另记录一个 favicon 的 404。由真实页面打开证据不足条款并核对审批按钮处于禁用状态，见 [首页截图](../artifacts/e2e_screenshots/phase2_fix/01_home_feishu_disabled.png)、[南京矩阵截图](../artifacts/e2e_screenshots/phase2_fix/02_nanjing_matrix.png)及[网络记录](../artifacts/phase2_fix/browser_matrix.json)。
- **加测公开采购资料**。财政部、工信部《数据库政府采购需求标准（2023 年版）》22 页原样入库评测语料，源 URL 和 SHA-256 见 [语料清单](../eval_fixtures/real_public/SOURCES.md)。这是公开采购需求标准。南京复测保留 TiDB 官方监控框架与容灾文档作为对照，语料组合与上次不完全相同，本轮状态统计用于验收，未计算同语料前后提升率。

### 真实服务耗时及 Token

| 阶段 | 耗时 | 报告的输入 / 输出 Token | 结果 |
| --- | ---: | ---: | --- |
| TiDB 监控框架抽取 | 32.093 秒 | 2,384 / 1,350 | 2 个原文块，8 个审核草稿，最大块 1,482 字符 |
| TiDB 主备容灾抽取 | 204.900 秒 | 11,622 / 8,325 | 9 个原文块，33 个审核草稿，最大块 2,000 字符 |
| 原文复核、资产审批与向量化 | 见运行数据 | 6,349 / 0 | 10 个逐字原文块经实际模型完成向量化，初次连接曾遇到 TLS EOF |
| 南京响应矩阵 | 121.418 秒 | 14,186 / 120 | 抽取 26 条，核验 20 条：12 `insufficient`、8 `no_evidence`、0 `supported` |
| 数据库采购响应矩阵 | 184.286 秒 | 27,931 / 234 | 抽取 22 条，核验 20 条：20 `insufficient`、0 `supported` |
| 南京正式方案首轮 | 91.320 秒 | 17,840 / 3,382 | `failed / AI_OUTPUT_INVALID`，原因见下文 |
| 南京正式方案修复后重跑 | 37.570 秒 | 8,768 / 1,518 | Worker 与方案均为 `completed`，可信门禁安全降级发布，FactLedger 0 条 |

南京矩阵另有 9,888 个预算预留 Token 未获服务商确认，数据库矩阵另有 24,877 个。预留量用于限制最坏消耗，未确认部分未当作实际账单用量。数据库矩阵 19 条通过模型输出核验，1 条在真实请求连接错误后标为 `rejected`，仍保持证据不足。南京矩阵 12 条相关候选完成模型校验，另外 8 条没有核验 LLM 请求。两轮追踪没有观察到模型所报数值与原文不符的修复反馈。

- [南京 20 条完整条款、要求指标、证据摘录与文档来源 CSV](../artifacts/phase2_fix/response_matrix.csv) · [原始 JSON](../artifacts/phase2_fix/matrix_raw.json) · [模型轨迹](../artifacts/phase2_fix/matrix_model_trace.jsonl)
- [数据库采购 20 条完整矩阵 CSV](../artifacts/phase2_fix/database_matrix.csv) · [原始 JSON](../artifacts/phase2_fix/database_matrix.json) · [模型轨迹](../artifacts/phase2_fix/database_model_trace.jsonl)

### 正向验收缺口与方案数据

南京 20 条矩阵项均通过实际审核服务标为待补证据。本轮公开 TiDB 文档不能证明南京采购对象的履约能力。数据库标准也未出现当前确定性比较器可核对并达标的单一可用率或并发条款。当前比较器尚不能将复合的 RTO/RPO、部署条件与同等范围的证据做数值对照。两份矩阵均无可审批入账的 `supported` 项，因此正式 FactLedger 承诺和浏览器数字回溯尚未通过真实数据验收。页面已将获准数字所在正文作为展开控件，显示条款版本、矩阵项版本、来源版本、原文与摘录哈希。

正式方案首轮越过了先前超时点，但发现 V2 审核剔除来源后的草稿仍带原引用，转换到旧的方案格式时触发 `AI_OUTPUT_INVALID`。修复后，拒绝的候选仍保留在审核账本，旧格式正文不会携带缺少发布源的未通过引用。原错误见[首轮结果](../artifacts/phase2_fix/solution_first_attempt.json)。

最终隔离回归执行 `python -m pytest -q -rs`，结果为 519 通过、5 跳过、2 个警告，用时 79.01 秒。5 个跳过项为两条缺少应用数据库环境配置的认证测试、一条手动开启的百炼 smoke，以及两条缺少 Node PPTX 渲染依赖的测试。两轮正式运行分别保留结果，未覆盖首轮记录。

重跑状态与实际响应见 [正式方案结果](../artifacts/phase2_fix/solution_result.json)。Playwright 打开真实会话并确认工作台渲染了重跑方案，两个原 503 接口仍返回 HTTP 200，页面无 5xx 或脚本异常，真实 JSON 与页面都没有可供点击的已发布数字。见 [方案工作台截图](../artifacts/e2e_screenshots/phase2_fix/03_solution_workspace.png) 和 [浏览器请求记录](../artifacts/phase2_fix/browser_matrix.json)。
## 原子条款与复合指标复测（2026-11-28）

本轮使用个人本地隔离数据库，启用 `APP_PHASE2_EVAL_MODE=true`，使用真实 `qwen3.8-max-0902` 和 `qwen3.7-text-embedding-flash`。公开原件复用已审批、已向量化的真实 TiDB 技术文档。正反例使用另一个工作区及专用构造证据。两个原件均走已注册的招标解析任务处理器，分别定点核验 12、14 条，单次选样上限 20。复现入口为 `python -m scripts.verify_atomic_tender_real`。浏览器入口为 `python -m scripts.verify_atomic_tender_browser`。

| 原件 | Worker 写入要求 / 未读页 | 矩阵结果 | 上传至解析完成 | 矩阵用时 | 已确认输入 / 输出 Token | 提供者请求 / 估算未确认 Token |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 南京工程交易系统配套工具软件采购（26 页） | 120 / 0 | 8 `insufficient`、4 `no_evidence` | 2.363 s | 37.657 s | 3,433 / 80 | 19 / 5,638 |
| 数据库政府采购需求标准（22 页） | 203 / 0 | 14 `insufficient` | 2.589 s | 51.082 s | 5,647 / 140 | 28 / 0 |

请求数包含模型和可记账的向量请求。未确认 Token 由预算器按估算计入，不能当作提供者账单。两份矩阵均完成全部选样，未触发预算熔断。历史前后样本数量及资产组合有差异，耗时仅代表各自一次运行。 [南京 JSON](../artifacts/atomic_tender_eval/nanjing.json) · [南京 CSV](../artifacts/atomic_tender_eval/nanjing.csv) · [数据库标准 JSON](../artifacts/atomic_tender_eval/database.json) · [数据库标准 CSV](../artifacts/atomic_tender_eval/database.csv)

| 定点用例 | 历史记录 | 本轮结果 |
| --- | --- | --- |
| 南京 PDF 第 6 页开标评审、第 25 页承诺函参考格式 | 两个页面均为 `insufficient`，附有 TiDB 候选 | 两个页面均为 `no_evidence` 且 `model_check=not_requested`。这两个已标记负例的退出率由 0/2 到 2/2 |
| 数据库标准物理第 10 页 #82–95 | 14 个编号压为一个 1,607 字符的页级矩阵项 | 14 个连续编号各一条，浏览器显示 14 张卡片 |
| 数据库标准 #95 JDBC | 第 10 页断开，续文落到第 11 页项开头 | 同一条包含“兼容 JDBC规范的数据库接口”，保留 `page=10`、`pages=[10,11]`、`table_row=95`，摘录 SHA-256 为 `d2cd05d19acdbef4b76589726d66cea5eead760de01e494e4fbe04604fc09023` |
| 数据库标准 #83 实例容灾 | 页级项无法逐项展示 RPO 和 RTO | 拆出 `RPO = 0 s` 和 `RTO < 30 s`。TiDB 原件摘录为“该方案的 Recovery Point Objective (RPO) 在秒级别，Recovery Time Objective (RTO) 可以达到分钟级别甚至更低”。两行均为 `imprecise`，故障范围及同条其余约束也仍需核实，整条保持 `insufficient` |

### 隔离正反例与正式方案

将 `RPO=0，RTO=15s` 作为隔离构造测量记录，审批后用真实 Embedding 入库。两条要求分别为 `RPO = 0 且 RTO < 1 分钟` 和 `RPO = 0 且 RTO < 10 秒`。归一化后，第一条的 `15 < 60` 使两个子条件均达标，判为 `supported`。第二条的 `15 < 10` 不成立，判为 `insufficient`，RPO 达标也不能放行。矩阵两条模型核验均为 `validated`，耗用 432 输入、52 输出 Token。

第一次生成 `completed`，但模型给原文加了前导描述和句号，原句对应的事实被拦截，账本为 0 条。该尝试耗时 32.166 秒，确认 4,057 输入、1,193 输出 Token。用同一已审批矩阵重跑，要求逐字填入经审批的条目和来源字段，Worker 实测 40.286 秒后为 `completed`，确认 8,058 输入、1,519 输出 Token。FactLedger 恰有 1 条，矩阵版本与来源 v1 可追溯，原文哈希为 `e3128979caf8c32d48b7ccd54b0e57002244be81ab6b1907de4c1882bdfc05c6`。隔离构造记录用于验证准入与追溯。 [首轮生成](../artifacts/atomic_tender_eval/isolated_first_attempt.json) · [通过记录](../artifacts/atomic_tender_eval/isolated.json)

### 浏览器及覆盖边界

Playwright 从 `index.html` 点击「情报与招标」和「招标响应」，在嵌入的 `v2_tender.html` 中选择复测文件。实测 14 张独立卡片、#83 的 RPO/RTO 两行、#95 的 JDBC 续文及两页定位。记录到 0 个 Console Error、0 个 `pageerror`、0 个 HTTP 4xx/5xx。 [RPO/RTO 截图](../artifacts/e2e_screenshots/atomic_tender_eval/database_p10_rpo_rto.png) · [JDBC 跨页截图](../artifacts/e2e_screenshots/atomic_tender_eval/database_p10_11_jdbc.png) · [浏览器错误记录](../artifacts/e2e_screenshots/atomic_tender_eval/browser_errors.json)

最终代码在全新隔离 PostgreSQL 库迁移后运行 `pytest -q -rs`，结果为 `531 passed, 5 skipped, 7 warnings in 98.02s`。五项跳过为两项需显式配置认证数据库的用例、一项需显式启用的百炼 smoke、两项需 Node 渲染依赖的 PPTX 用例。最终比较器还使用本轮已保存的原始证据重放了数据库标准 #83、隔离正反例及账本原文版本和哈希校验。

当前轻量拆分使用文本行、编号及相邻页一致表头。整页无可提取文本仍使用 `unreadable_pages` 和已有人工覆盖确认门槛。带文字页眉的图片正文仍需人工查阅。复合准入本轮覆盖 RPO/RTO 与明确的 AND，其他未识别的硬条件保留待核验，既有单项指标核验继续使用原有规则。既有 JSON 记录可直接读取，已上传文档若要应用新粒度需重新解析。复测脚本在快照库内重新绑定原件到当前运行目录；初次只刷新任务时招标对象仍为旧状态，随后通过重新读取数据库实际状态使用原覆盖门槛。

## 闭环 1 · 定性功能准入与矩阵并发

在 `APP_PHASE2_EVAL_MODE=true` 的隔离库复用已审批的 TiDB 文档与向量，以 `qwen3.8-max-0902` 和 `qwen3.7-text-embedding-flash` 核验数据库标准第 9–10 页 #76–95。使用 `APP_MATRIX_VERIFY_CONCURRENCY=4`，每个并发条款使用独立只读 Session，模型核验在释放候选读取 Session 后执行。写入者按条款顺序提交矩阵，预算锁拒绝超限请求后关闭后续派发，已完成的条款仍会提交。评测矩阵没有改动原工作区数据。 [复测入口](../scripts/verify_qualitative_tender_real.py)

| 运行 | 范围与结果 | 耗时 | 已确认输入 / 输出 Token | 请求数 |
| --- | --- | ---: | ---: | ---: |
| 历史串行 | 20 个页级条目，20 `insufficient` | 184.286 s | 27,931 / 234 | 44 |
| 本轮并发 4 | 20 个原子条款，1 `supported`、19 `insufficient`，全量处理完成 | 29.296 s | 12,407 / 981 | 43 |

观察到本轮少用 154.990 秒。两轮样本粒度、模型输入及核验策略有差异，耗时差不能单独归因于并发。首轮定性请求未显式注明 `JSON` 格式，出现模型拒绝和大量未确认用量，80,000 Token 预算拦住后续派发，保存了 14 条已完成结果。明确请求格式后，同一预算完成 20 条且未确认用量为 0。 [历史基线](../artifacts/phase2_fix/database_matrix.json) · [首轮预算截停](../artifacts/qualitative_tender_eval/matrix_first_attempt.json) · [本轮明细](../artifacts/qualitative_tender_eval/matrix.json) · [矩阵 CSV](../artifacts/qualitative_tender_eval/matrix.csv)

| 条款 | 实测与人工复核 |
| --- | --- |
| #80 快速切换 | `supported`。人工核对 PDF 第 9 页表格，要求列指定主库故障时切换至备用库并保持服务。说明列另举计算节点故障的例子。TiDB 原文为「- 快速切换：在主集群发生故障的情况下，系统可以快速切换到备用集群，继续提供服务。」支持主备切换功能。该摘录没有承诺具体切换时间或零中断。 |
| #82、#84 | 仍为 `insufficient`。本轮没有取得覆盖所有子点的直接引文，主备同步或容灾相关词不能单独支持完整的多副本、日志备份及部署管理要求。 |
| #83、#85、#86 | 均为 `insufficient`。RPO/RTO 逐项仍只有量级描述，不能满足精确阈值或故障场景要求。 |
| #93、#94、#95 | 均为 `insufficient`。CPU 数量门槛保持严格路径，ODBC/JDBC 未获直接引文。 |

审核通过 #80 使用真实产品 `review` API。持久 Worker 生成正式方案为 `completed`，FactLedger 收录 1 条经批准的原文，SHA-256 为 `2c5c25557f78b1b979d732fb026f29aae004df78f1ac2b584eacb2e77cd22803`。Playwright 从 `index.html` 核对完整矩阵与逐点对照，然后点击方案里的该声明并复算页面展开原文的哈希。浏览器记录 0 个 Console Error、0 个 `pageerror`、0 个 HTTP 4xx/5xx。 [账本实录](../artifacts/qualitative_tender_eval/closure.json) · [功能逐点核对截图](../artifacts/e2e_screenshots/qualitative_tender_eval/01_capability_checks.png) · [方案点击溯源截图](../artifacts/e2e_screenshots/qualitative_tender_eval/02_solution_original_quote.png) · [浏览器错误记录](../artifacts/e2e_screenshots/qualitative_tender_eval/browser_errors.json)

全新隔离 PostgreSQL 跑完迁移和 `pytest -q -rs`，结果为 `543 passed, 5 skipped, 7 warnings in 71.49s`。新增用例验证逐点原文覆盖、标题及篡改引文拒绝、定量路径隔离、四个独立读取 Session 与预算竞争。预算竞争用例让四条同时进入，其中三条完成、一条预留失败，后续四条未派发，数据库保留三个完成项并按原条款顺序返回。

## 闭环 2 · 本地资料上传与 Worker 断点恢复

新迁移 `8270df853544` 添加本地文件元数据及分块检查点。在全新隔离 PostgreSQL 中使用真实 FastAPI、Chrome 和实际 Worker 进程验收。外部依赖使用可计数的本机 HTTP 模型桩，测试未调用真实百炼或飞书。 [验收脚本](../scripts/verify_source_imports.py) · [实录 JSON](../artifacts/source_import_closure/run.json)

| 验收 | 实测结果 |
| --- | --- |
| 文件入库 | 官方 TiDB Markdown、标准 DOCX、UTF-8 TXT、混合 PDF 均通过上传 API 进入待审核。逐个校验上传原件与保存正文的 SHA-256，并验证经验摘录逐字出现在实际入库正文中，摘录哈希可复算。 |
| PDF 检测 | 3 页混合 PDF 的 `unreadable_pages=[2]`、`image_pages=[2,3]`。纯图页和带文本的图片页均在资料详情和待审核经验抽屉提示人工核对。 |
| 经验 Worker 中断 | 第 2 块提交后、第 3 块发出前强杀 Worker。租约自动到期后重新启动，原任务完成。4 块调用分别为 `[1,1,1,1]`，生成 1 条待审核经验，0 次向量化。 |
| 能力 Worker 中断 | 同样在第 2 块提交后强杀。恢复后 4 块调用分别为 `[1,1,1,1]`，生成 4 条不同的待审核能力，0 次向量化。 |
| 浏览器 | 从资料中心真实选文件提交。无 Worker 时页面展示等待提示，启动后自动刷新到待校验，能进入审核。全程 0 个 Console Error、0 个 `pageerror`、0 个 HTTP 4xx/5xx。 |

最终全量隔离回归为 `551 passed, 5 skipped, 8 warnings in 74.74s`。跳过仍是两项显式认证库用例、一项可选真模型 smoke、两项 PPTX 渲染依赖用例。另在独立空库运行 Windows `scripts\start_local_dev.cmd -Port 18763 -Migrate`，迁移成功，Web 健康接口返回 HTTP 200，Worker 日志出现正常启动记录。

图片告警检测 PDF 的图像资源和内联图，可能包含普通插图。系统保存规范化正文与原件指纹；解析成功后释放队列中暂存的上传字节。检查点与最终草稿写入受任务租约持有者约束。若外部提供者已处理请求而本地还未提交该块，中断恢复可能重新请求该未提交块。 [等待提示](../artifacts/e2e_screenshots/source_import_closure/01_waiting_for_worker.png) · [资料详情](../artifacts/e2e_screenshots/source_import_closure/02_pdf_coverage.png) · [审核页面](../artifacts/e2e_screenshots/source_import_closure/03_review_coverage.png)
