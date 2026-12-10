# Genus 综合 MCP

VS Code Local 模式通过 `stdio` 启动本机的 Genus MCP。MCP 通过本机的 LSF 客户端提交综合任务，LSF 执行节点加载 `genus/21.18` 并运行 Genus。MCP 需要 Python 3.7 或以上版本。

## 在本机配置 VS Code

把整个 `eda-genus-mcp` 目录放到本机。进入这个目录，复制配置文件，填写本机标准单元 Liberty filelist，再运行环境检查。也可以直接配置 Liberty 文件或目录。

```bash
cp project.example.json project.json
# Set the std_cell.filelists path in project.json.
python3 eda_mcp.py --config project.json --check
```

`--check` 展开各工艺 profile 的 corner 和 VT 库匹配结果，检查本机的 `bsub`、`bjobs`、`bkill` 并运行 `genus -version`。从加载了 LSF 环境的终端启动 VS Code，让 MCP 继承 LSF 设置。用真实 `smoke` 综合可以验证队列、执行节点上的许可证和 Tcl 命令。可在 `project.json` 顶层设置 Bash 初始化脚本 `module_init`，或配置 `"module_paths": ["/opt/eda/module"]`，让 MCP 在 `module load` 前执行 `module use`。

### Linux 上的 VS Code Local

用 VS Code 打开 `eda-genus-mcp` 目录并选择 Local 会话。随包的 [`.vscode/mcp.json`](.vscode/mcp.json) 会从该目录读取 `eda_mcp.py` 和 `project.json`。如果 VS Code 打开的是自己的 RTL 工程，把 `eda-genus` 条目合并到工程的 `.vscode/mcp.json` 的 `servers` 对象里，并将 `args` 中的两个文件路径改成本机绝对路径。VS Code 会通过标准输入和输出连接 MCP。

### Windows 上的 VS Code Local

Windows 的 VS Code 可以通过 `wsl.exe` 启动同一台电脑上的 WSL 进程。把 `Ubuntu` 换成已配置 LSF 客户端的发行版名称，并使用 WSL 和 LSF 执行节点都能访问的共享路径。MCP 包、Python、工程文件、库和任务目录都需要在执行节点以同样的绝对路径访问。

```json
{
  "servers": {
    "eda-genus": {
      "type": "stdio",
      "command": "wsl.exe",
      "args": [
        "--distribution", "Ubuntu", "--exec", "python3",
        "/shared/tools/eda-genus-mcp/eda_mcp.py",
        "--config", "/shared/tools/eda-genus-mcp/project.json",
        "--transport", "stdio"
      ]
    }
  }
}
```

### 首跑 smoke

在 VS Code 的 **MCP: List Servers** 中启动 `eda-genus`。示例 `project.json` 的工艺 profile 叫 `pdk`。将 `project_dir` 换成包内 `smoke` 目录的实际绝对路径，用以下参数调用 `genus_preflight`，再调用 `genus_submit`。

```json
{
  "profile": "pdk",
  "corner": "ss",
  "project_dir": "/shared/tools/eda-genus-mcp/smoke",
  "top": "genus_smoke",
  "rtl": ["genus_smoke.sv"],
  "sdc": ["genus_smoke.sdc"],
  "require_clocks": true,
  "timeout_s": 600
}
```

用返回的 MCP `job_id` 查 `genus_status`。综合完成后可读 `setup`、`i2r`、`r2r`、`r2o`、`i2o`、`gates` 和 `area`。样例 RTL 有两级流水和一条组合输入到输出路径，只需要标准单元库。

## 工艺库和每轮输入

`project.json` 中的 `profiles` 保存工艺配置。迁移旧配置时，每个 profile 保留 `corners`、`default_corner` 和可选的 `module`。原来的顶层、RTL、SDC、宏、工程目录和综合参数移到每次 MCP 调用。库路径和可选的服务设置 `module_init`、`module_paths`、`state_dir` 的相对路径都从 JSON 所在目录解析。

```json
{
  "genus_module": "genus/21.18",
  "profiles": {
    "pdk": {
      "default_corner": "ss",
      "corners": {
        "ss": {
          "std_cell": {
            "filelists": ["/pdk/ss/std_cell.f"],
            "vt_patterns": {"SVT": ["*_svt_*"], "LVT": ["*_lvt_*"]},
            "default_vt": "SVT",
            "common_patterns": ["*_shared_*"]
          },
          "memory": {"filelists": ["/pdk/ss/memory_lib.f"]},
          "lp_cell": {"filelists": ["/pdk/ss/lp_cell.f"]},
          "other_cell": {"filelists": ["/pdk/ss/analog_lib.f"]}
        }
      }
    }
  }
}
```

- `std_cell` 为必填库。可选的 `memory` 放存储宏，`lp_cell` 放隔离单元、level shifter 等低功耗单元，`other_cell` 放模拟 IP 等其他 Liberty 模型。各类库的 `filelists` 可以列出一个或多个 `.f`。每个 `.f` 里列出 `.lib` 或 `.lib.gz` 路径，相对路径以该 `.f` 所在目录为基准。支持 `$VAR`、`${VAR}`、带引号的空格路径、`#` 注释和以 `//` 开头的注释行。MCP 展开列表并去重后，将四类库一起传给 Genus `read_libs`。
- 各类库也可用 `files` 直接列库，或用 `dirs` 配合 `patterns` 搜索，每个搜索规则至少命中一个库。`vt_patterns` 按文件名或完整路径做大小写无关的匹配。`common_patterns` 可保留各 VT 共用的标准单元库。`vt` 只筛选标准单元库，其余三类库按该 corner 的配置加载。`genus_list_profiles` 列出 VT 选项，`genus_plan` 分别列出实际用到的各类库。若配置了多个 VT，可以用 `default_vt` 指定默认值，也可以每次调用都传 `vt`。
- Liberty 中的 macro 名需和 RTL 实例引用的模块名一致。配置任一可选库时，综合脚本让 Genus 将同名实例优先绑定到技术库组件。这个规则也适用于与 RTL 模块同名的标准单元。 [Cadence Genus 属性参考](https://www.scribd.com/document/855229628/Genus-Attref)
- Agent 向 `genus_plan` 或 `genus_submit` 提供 `profile`、`top`、`sdc`，以及 `rtl` 或 `filelists` 中的一项。`project_dir` 默认为 MCP 进程工作目录，RTL、filelist、include 和 SDC 的相对路径以它为基准。可同时提供 `include_dirs`、`defines`、`language`、`require_clocks`、`effort` 和 `max_paths`。每个顶层 filelist 对应一次 `read_hdl -f`，共享宏状态的文件放进同一个 filelist 或 `rtl` 数组。LSF 执行节点开始综合时会读取工程文件。

```json
{
  "profile": "pdk",
  "corner": "ss",
  "vt": "LVT",
  "project_dir": "/proj/soc",
  "top": "soc_top",
  "filelists": ["syn/rtl.f"],
  "sdc": ["syn/base.sdc", "syn/interface.sdc"],
  "include_dirs": ["rtl/include"],
  "defines": ["SYNTHESIS"],
  "effort": "high",
  "n": 8,
  "mem": 64000
}
```

### 通过 MCP 维护项目配置

`genus_project_config` 管理 MCP 启动参数 `--config` 指向的文件。先调用 `{"action":"get"}` 读取当前配置和 `revision`。用 `validate` 预览时，把下面的 `action` 改为 `validate`，省略 `revision`。也可以只传 `{"action":"validate"}` 检查现有配置。校验会使用综合流程的库解析规则，检查各 profile、corner 和 VT 的库路径、filelist 和匹配结果。

例如，为现有 `pdk` 的 `ss` corner 设置 memory 库时，使用 `get` 或 `validate` 返回的 `revision` 提交这次变更。

```json
{
  "action": "update",
  "revision": "<返回的 revision>",
  "patch": {
    "profiles": {
      "pdk": {
        "corners": {
          "ss": {
            "memory": {"filelists": ["/pdk/ss/memory_lib.f"]}
          }
        }
      }
    }
  }
}
```

`patch` 按层合并对象，数组整组替换，`null` 删除指定键。新增 profile 或 corner 时须提供其必填字段。更新前会校验候选配置，文件会一次性写入。如果 `ok` 为 `false`，在 `issues` 查看原因。遇到 `revision_conflict` 时，先用 `get` 读取最新配置再重新提交。

工艺和其他服务设置在当前 MCP 会话中立即用于后续调用。已有 `plan_id` 仍使用保存时的库和流程设置。修改 `state_dir` 会返回 `restart_required: true`，重启后切到新目录。原任务和快照留在原目录，需要在原配置目录设置下查询或复跑。修改 Genus module 后，可以用 `--check` 验证现场版本。

## LSF 资源和任务状态

每次 `genus_submit` 用 `bsub` 提交，默认资源参数如下。

```bash
bsub -q dig -n 1 -M '500GB!' -R 'rusage[mem=20000] span[hosts=1]'
```

`n` 对应 `-n`，同时设置 Genus 的 CPU 上限。`mem` 是 `rusage[mem=...]` 的预留值，单位取决于集群配置。`-M 500GB!` 是单独的内存硬限制。`genus_plan` 返回将使用的 `bsub_args`。 [IBM LSF 资源参数说明](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=requirements-resource-requirement-strings)

任务目录默认位于 `~/ai_syn`。每轮按 MCP 主机的本地时间建立 `YYYYMMDD_HHMMSS_<随机ID>` 目录，包含输入、脚本、日志和结果。可以用 `state_dir` 覆盖根目录。使用默认设置时，旧任务仍可通过原 ID 在 `~/mcp_eda_genus_syn` 查询。

`genus_status` 返回 MCP `job_id` 对应的 `lsf_job_id`、最近查询的 LSF 状态和 Genus 阶段。关闭 VS Code 后，已提交的 LSF 任务可以继续运行。重新打开后用原 MCP `job_id` 查结果。排队默认超时 3600 秒，可用 `queue_timeout_s` 调整。综合时限用每轮的 `timeout_s` 设置，默认 7200 秒。后台监控进程超时会向 LSF 发 `bkill` 请求，状态会注明请求是否被接受。LSF 也会通过 `-W` 执行按分钟向上取整的运行时限。

`genus_preflight` 可以检查本机 LSF 命令、任务目录和本轮工程输入。`genus_list_jobs` 可按状态找回最近的 MCP ID。`genus_recover` 用已知 LSF ID 或提交时保存的唯一 job name 查询调度器，供 Agent 接续查看。如果 `bsub` 回执不明确，提交进程也会先按 job name 查询，Agent 应复用该 MCP ID 继续检查状态。`genus_cancel` 接受 MCP ID，在提交前取消本地排队，或向 LSF 请求终止已派发的任务。结果中的 `cancellation.accepted` 表示 LSF 接受请求，调度器报 `EXIT` 后会显示 `cancelled`。

## 固定输入和复跑

`genus_plan` 继续提供只读预览。要保存基线，用相同的输入调用 `genus_prepare`，再用 `{"plan_id":"<返回的 plan_id>"}` 调用 `genus_submit`。可以重复用同一个 `plan_id` 提交。直接给 `genus_submit` 传设计参数时，也会先创建一个新快照，再进入 LSF 队列。

快照默认复制 `project_dir` 下的工作树，包括当前尚未提交的 RTL。RTL、filelist、include 目录或 SDC 位于同一工程的其他子目录时，用 `snapshot_root` 指定它们的共同根目录。快照放在 `state_dir/.plans`，每个任务再从该快照创建独立的 `workspace`，并写出 `manifest.json` 和 `inputs.json`。输入摘要包含 `plan_id` 和 `input_sha256`。MCP 自己的状态目录、`.git` 和缓存目录会从复制范围排除。

把嵌套 filelist、include、SDC `source` 文件和设计所需的数据放进快照根目录。工程内相对引用保留目录结构，常见 filelist、HDL include、SDC 和 Tcl 中的工程绝对路径会重定向到任务目录。指向快照根目录的工程路径环境变量也随计划记录并重定向。Tcl 在运行时从根目录之外计算出的路径属于现场依赖，外部符号链接会在快照清单中列出。PDK Liberty 仍从共享目录读入，MCP 固定本轮选中的文件并保存 SHA-256，Genus 启动前核对库和工作区内容。

## 报告、网表和 Agent 工具

| 产物 | `artifact` 名称 |
| --- | --- |
| 全局 setup/max 路径和 Genus 原生时序汇总 | `setup`, `timing_summary` |
| 输入→寄存器、寄存器→寄存器、寄存器→输出、输入→输出的 setup 路径 | `i2r`, `r2r`, `r2o`, `i2o` |
| Gate、分层面积、QoR、功耗估算 | `gates`, `area`, `qor`, `power` |
| 约束覆盖、未解析实例检查 | `timing_intent`, `unresolved` |
| 映射后的 Verilog 网表、导出 SDC | `netlist`, `sdc` |
| JSON 摘要、输入清单、快照清单、可复跑 Tcl、日志 | `summary`, `inputs`, `manifest`, `script`, `log`, `genus_log`, `worker_log`, `lsf_log` |

| 工具 | 调用参数示例 |
| --- | --- |
| `genus_list_profiles` | `{}` |
| `genus_project_config` | `{"action":"get"}`，还可用 `validate` 或带 `revision` 的 `update` |
| `genus_plan` | 使用上面的每轮输入，预览时序库、工程输入和 LSF 资源 |
| `genus_preflight` | `{}` 检查本机，也可传同一组设计参数检查路径和快照范围 |
| `genus_prepare` | 传每轮输入并保存快照，返回可复用的 `plan_id` |
| `genus_submit` | `{"plan_id":"<PLAN>"}` 或完整的每轮输入 |
| `genus_status` | `{"job_id":"<ID>"}` |
| `genus_list_jobs` | `{"limit":10,"state":"interrupted"}` |
| `genus_recover` | `{"job_id":"<ID>"}`，查现有 LSF 作业 |
| `genus_cancel` | `{"job_id":"<ID>"}`，请求取消任务 |
| `genus_read_artifact` | `{"job_id":"<ID>","artifact":"r2r","offset":0,"max_bytes":16384}` |
| `genus_compare` | `{"baseline_job_id":"<ID>","candidate_job_id":"<ID>"}` |
| `genus_compare_experiments` | `{"job_ids":["<BASE>","<RUN1>","<RUN2>"]}` |

Genus 21.18 的 `report_timing` 使用默认 setup/max 模式，按起点和终点生成分类报告。`hold.rpt` 记录 hold 不可用，摘要中对应的 slack 为 `null` 并列入 `unavailable_timing`。hold 需要使用实际的 min-delay STA 结果。

`genus_status.state` 表示执行结果，`design_status` 表示设计的 setup 检查结果。`succeeded` 表示综合和产物生成完成。`design_status` 的 `violated` 表示有 setup 违例，`meets_setup` 表示 setup 满足且报告提供了完整的约束覆盖证据，`incomplete` 表示证据不足。`summary.quality` 提供时钟周期、最差路径的起点／终点／slack、违例和未约束端点数，以及按瓦表示的总功耗、漏电、内部和翻转功耗。目前功耗活动使用 Genus 默认设置，报告没有给出可确认的计数或功耗时相应字段为 `null`。`quality.scope` 为 `genus_setup`，hold 状态独立记录。日志默认从末尾读，报告默认从开头读。翻页时把 `next_offset` 作为下一次 `offset`。 [Genus 时序报告参考](https://www.scribd.com/document/440785441/Genus-Quick-Start-Timing-pdf) · [Genus 功耗报告参考](https://www.scribd.com/document/955893753/Genus-Timing)

`genus_compare` 返回两轮摘要及 `candidate - baseline` 的差值。顶层、corner、VT、工具版本、流程脚本、直接加载的 SDC 内容或 Liberty 指纹变化时，返回差异并省略差值。`summary.provenance` 记录两轮各自的输入快照，可追溯 RTL、include 和嵌套 filelist 的变化。

`genus_compare_experiments` 用于扫频、切 VT 或切 corner。默认第一轮为基线，可从同组 ID 中用 `baseline_job_id` 指定。响应中的 `rows` 和 `markdown` 并排显示每轮配置、目标时钟周期、setup 结论、WNS/TNS、面积和功耗。需要估计吞吐时，在准备或直接提交时传 `initiation_interval_cycles`。多时钟设计再传 `throughput_clock` 选择时钟。表内吞吐按目标频率和给定的启动间隔计算，还需结合该轮 `design_status` 判断目标频率能否达到。

本地测试可运行 `python3 -m unittest discover -s tests -v`。Tcl 和任务流程的测试替身覆盖分组、报告和错误处理。上线时用实际 `genus/21.18`、许可证及 PDK 运行一次 `smoke`，确认工具命令兼容性和报告内容。Common UI 命令参考见 Cadence 的 [Genus User Guide](https://www.iccircle.com/static/upload/temp/img20250710134249.pdf) 和 [Genus Timing Analysis Guide](https://www.scribd.com/document/955893753/Genus-Timing)。
