# 源文件检查

日期：2026-12-07。入口为项目交付的“源文件检查”。发布状态见交接文档。

## 范围与复用

这是交付前的源文件质量检查，不新增科学性质数值、PropertyRecipe、报告证据或执行器，也不改变已有报告/导出流程。遵循分析规范的确定性检查与来源边界，复用项目交付文件清单、task_paths任务族解析、原INCAR/POSCAR解析器和有界源文件读取器。检查不调用模型/SSH、不修改计算文件、任务、配置或科学结果；只有用户点击时读取本地最近镜像。

## 检查合同

结果版本`source-check.3`。FAIL表示已确认的差异或无效输入，WARN表示漂移提醒、缺输入/显式值/原子对应或映像覆盖不足，PASS仅表示对应已读取检查项满足条件，不代表远端完整性、收敛、基态或科学结论充分。

| 规则族 | 首发内容与等级 |
| --- | --- |
| 核心精度 | ENCUT、EDIFF、EDIFFG在同项目的目录间跨阶段比较，不同显式值FAIL；SIGMA仅在非频率目录间比较，频率阶段独立要求0.05 |
| 横向可比性 | PREC、ISMEAR、IVDW、GGA、METAGGA、LREAL、LASPH漂移WARN |
| 自旋与磁性 | ISPIN、LSORBIT、LNONCOLLINEAR漂移FAIL；NUPDOWN、MAGMOM漂移WARN；MAGMOM数量/语法错误FAIL |
| 功能与泛函 | LDAU、LDAUTYPE、LHFCALC、AEXX、HFSCREEN漂移WARN；U/J/L数组按元素映射漂移WARN、数量错误FAIL |
| 阶段匹配 | 静态/DOS要求IBRION=-1、NSW=0；优化/NEB要求IBRION=1/2/3、NSW>0；频率要求IBRION=5/6/7/8、SIGMA=0.05；MD要求IBRION=0、NSW>0、POTIM>0。缺显式值WARN |
| 跨文件 | POSCAR元素顺序逐项对照POTCAR TITEL（兼容Fe_pv等后缀），明确不符FAIL，VASP4无元素名/无TITEL时WARN |
| NEB固定原子 | 同一NEB任务各映像（含00和末态）的原子数、元素顺序和每原子的三个T/F方向逐项检查，不仅比较“是否有任一F”。不一致FAIL；缺映像、缺IMAGES/覆盖不符WARN |
| 参数有效性 | 核心数值有限、ENCUT/EDIFF/NELM为正、SIGMA/NSW非负，NSW/IBRION/ISPIN/NELM为整数，ISPIN仅1/2；布尔标签需有效 |

数值大小写、D/E指数与等值小数归一化；INCAR支持分号、注释、多行和重复键的最后值。缺失不默认填成已验证的VASP默认值，也不以多数值自动修复少数值。

MAGMOM展开`n*value`后，普通磁性为N个值，LNONCOLLINEAR/LSORBIT为3N。跨目录只在元素组成和分量数相同的组内按元素及组内原子序号对齐，不能证明不同构型中的物理位点相同；不同组成/分量数单独提示无法对齐。LDAUU/LDAUJ/LDAUL是每元素种类一项，不是每原子一项；按POSCAR元素种类映射到对应原子，元素顺序调整并同步调整U数组不误报，重复元素物种需人工确认分组身份。LDAU显式关闭时不比较无效的U/J/L功能漂移，显式数组仍检查数量。

## 来源、阶段与扩展

复用实际导出的本地INCAR/POSCAR/POTCAR路径，普通任务files优先、平铺/差分分块兼容、conN合并到任务族。NEB主INCAR/POTCAR结合各映像POSCAR，优先读取files/00…NN/，旧neb_images目录兼容；根目录遗留POSCAR不冒充映像输入。读取通过原有NOFOLLOW目录遍历及完整文件哈希/稳定性检查，INCAR64KiB、POSCAR1MiB、POTCAR32MiB；POSCAR原子数上限20000，数组展开上限60000。异常读取标缺失/不可核实，不当作通过。结果返回源路径和SHA256，不返回POTCAR正文。

阶段优先级：本次检查的`stages[项目内目录]`声明 → 项目元数据`source_check_stages[目录]` → 任务`source_check_stage`或`stage` → 目录名（opt/static/scf/ele/dos/pdos/frac/freq/frequency/neb/md等词段）→ task_type。UI调整仅用于当前窗口的后续重查，不持久化，不改INCAR或项目数据。无法确定时WARN。阶段声明影响阶段规则及SIGMA的比较范围；除频率SIGMA例外外，可比性标签仍跨阶段比较。

`backend/source_checks.py`的`PARAMETER_RULES`声明标签、族和漂移等级；追加条目即可加入跨阶段归一化比较与接口规则目录。额外的数组、阶段和跨文件约束集中在纯检查函数`check_records`；新增规则输出同一finding合同（rule_id/family/level/title/message/directories/evidence），页面按族、等级和目录动态展示。规则版本或科学含义变化需更新VERSION；不接收用户提交的可执行规则代码。

## 接口与页面

GET `/api/projects/{id}/source-check`按现有声明只读检查；POST同地址接收`{stages:{"opt/model1":"opt"},exclude_directories:["free_energy/P/1/frac"]}`进行本次声明重查，支持opt/static/dos/frequency/neb/md/unknown。逐项目鉴权后才读取，声明只能引用当前项目返回的目录；非法目录400，模型校验按原400合同。两个接口no-store。沿用原认证与token scope；POST需要原写请求scope，但业务不落盘。

`exclude_directories`支持字面相对目录及其子目录（按`/`边界匹配，`opt/A`不会误排除`opt/AB`），须覆盖至少一个当前项目计算目录；不支持排除单个NEB映像，应选择整条NEB路径。排除目录跳过输入正文读取、逐项规则和跨目录比较。`directories`仍返回全目录清单并标注`excluded`，`summary.directories/readable_incar`只统计参与检查的目录，另有`summary.excluded_directories`及顶层本次排除项。存在排除时总状态至少WARN，并注明结论仅适用于剩余范围；全排除时不返回检查项或PASS。UI选择与阶段声明一样仅当前窗口有效，重新检查后生效，清空再重查可恢复。

同规则、同标题、同参数及同等级的检查合为一项，目录去重，保留各目录的参数值、原因和来源；不同等级分开展示。summary按合并后的检查项计数。每行证据增加`message`保留原始原因，原因不同时总项提示展开查看。

页面默认显示WARN/FAIL，可看通过项；支持规则族/参数/目录及逐目录原因搜索，逐项展开证据、文件路径和哈希。阶段声明表与合并证据表分页，重查保留阶段展开状态；错误重试不修改文件。检查不拦截原导出、报告或作业操作，不授予额外执行权限。

## 必要验证

`tests/test_source_checks.py`：已通过21项定向检查，覆盖归一化/分号/注释、跨阶段核心与可比性、自旋/数组、元素映射、功能漂移、阶段声明/元数据优先级、阶段规则、POTCAR后缀/顺序、VASP4缺名不假报匹配、NEB部分方向/端点/缺图及缺INCAR仍独立检查约束、平铺与续算归并、缺失/符号链接、注册扩展、真实HTTP鉴权及检查不落盘。新增频率SIGMA独立校验/阶段切换、8目录同类问题合并且逐目录原因完整、等级分离及汇总计数。另覆盖排除前后比较与输入读取范围、同名前缀边界、仅排除频率子目录、整条NEB路径、全部排除、清空恢复、非法路径及HTTP合同。使用临时data/密钥和Mock SSH。

`tests/browser/project-export.cjs`已通过真实App组件/HTTP Mock检查：合并项及各目录不同原因、原因搜索、证据展开、参数搜索、通过项筛选、阶段声明重查及不豁免ENCUT、失败重试、手机布局、原报告DOM保持，检查/打包排除与清空恢复、全排除禁用、路径选择与下载参数一致，以及原文件树与ZIP下载。类型检查通过；构建与发布结果统一见交接文档。真实本地只读抽查已能返回精度漂移及NEB约束差异；N_Graphene_RuCu_NO3RR的`free_energy/M2_NO3RR/1/frac`按频率SIGMA=0.05通过，9目录缺输入提醒合为一项。不代表已核对远端当前文件或自动修复。
