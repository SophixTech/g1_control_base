# G1 双臂诊断

## 推理机

正常使用 `scripts/run_lingbot_v2_server.sh` 和 `scripts/run_lingbot_v2_g1_client.sh` 即可。新进程默认启用。不会附加到已运行的客户端或服务端。启动前设置 `G1_DIAGNOSTICS=0` 可关闭对应端的完整采集。显式设置 `OPEN_RAIL_TRACE_JOINT` 时，客户端仍采用原单关节模式。原单关节分析脚本只读旧格式。

默认保存在项目的 `logs/g1_diagnostics/run-<启动时间ns>/`。可设置 `G1_LOG_DIR` 指向独立目录。服务端独立建目录，客户端和机器人工作进程共用一次会话目录。状态接口 `GET /api/client/status` 的 `data.joint_trace` 显示客户端目录、队列长度、丢失数量和写入错误。另两个进程的状态见各自的 health 事件。

在项目根目录执行以下命令。发现异常时先按现场流程处理，随后尽快标记，避免滚动覆盖。标记只影响本机日志，不向 G1 发送任何指令。

```bash
.venv/bin/python scripts/g1_diagnostics/report.py --mark
.venv/bin/python scripts/g1_diagnostics/report.py logs/g1_diagnostics --start 20:21:30 --end 20:22:45
```

时间过滤按运行报告的主机时区，起止时间在同一日内。跨日或多轮建议指定单个 run 目录。输出包括计数、异常时间线、上报的队列丢失数、耗时统计。每种耗时取前 20 万个样本，事件明细上限 5000 条。零丢失只说明采集队列情况，不能推断总线完全无丢包。

## Orin

在推理机项目根目录执行。用 agi 用户的 SSH 登录方式认证，输入密码时不会回显。无需将密码写入项目。安装会在用户目录部署和启动单独的 systemd 用户服务，重复安装只重启该采集服务。

```bash
bash scripts/g1_diagnostics/orin.sh install
bash scripts/g1_diagnostics/orin.sh status
bash scripts/g1_diagnostics/orin.sh collect
bash scripts/g1_diagnostics/orin.sh stop
```

命令分别用于安装、检查、取回、停用。按需执行。采集程序跟随 HAL 和 fault_manager 日志，查询时间服务、进程状态并尝试订阅本机 Cosine 话题。它不会启动 SDK 机器人控制对象、切换模式或发动作。日志来自当时的总线，单凭话题无法辨别 VR 和推理的发布者。用 PC 的策略、复位和手动操作事件辅助定位。

- 安装回执位于本机 `logs/orin/install.log`。检查 `active`、`hal.txt` 和 `topics.txt`。topics 为本次启动以来见过的话题，持续性看 health、topic_gap 与 topic_recovered。
- 若缺少 Cosine Python 包、接口类型或运行环境，DDS 可能没有数据。此时检查 dds-start.log，HAL 文件跟随独立运行。未出现的命令话题也可能尚未发布。
- 服务安装于 `~/.config/systemd/user/g1-diagnostics.service`，脚本在 `~/.local/share/g1-diagnostics`，日志在 `~/.local/state/g1-diagnostics`。用户服务随用户管理器启动。若 Linger=no，最后一次注销后服务可能停止。本脚本不修改系统登录策略。
- collect 取回已经封段的文件，保留在本机 `logs/orin/*.tar`。在事件发生约 40 秒后收集可覆盖后续窗口。直接运行 `.venv/bin/python scripts/g1_diagnostics/report.py logs/orin/文件名.tar` 即可读取。上电和关机期间可能没有采集数据。

## 如何定位左右臂卡顿

1. `request → server_received → model_start → model_done → server_reply → response` 通过 chunk_id 对齐。检查 response.accepted、queue_ms、model_ms、elapsed_ms。超时后的 None 也可能表示断连。模型输出是已还原到 16 维的动作，不记录相机图像、语言原文或模型内部张量。
2. `model_chunk.actions` 是 [采样点,16]。前 7 个数是左臂，随后 7 个是右臂，最后两个为左右夹爪。intra_chunk 和 inter_chunk 的 positions、velocity、acceleration 为 [通道,采样点]。grid_s 以秒为单位。目标索引和控制是否开启会影响衔接。
3. `command_submit → worker_dispatch → sdk_command` 用 command_id 关联。看执行索引、剩余点数、目标、队列延迟、夹爪限频和延迟以及 command_discard。sdk_command 只表示 SDK 调用返回。独立核对 Orin 上的 arm_command。实际执行点以 target 为准，raw 是按索引比例映射的参考值。
4. `topic` 下的 arm_joint_state 给出双臂位置、速度和 effort。left_arm_data 与 right_arm_data 分别含电机 id、enable、position、velocity、effort、current、voltage、temperature、status、err_code 和上层 system_error 等原始字段。空字段及默认值不能单独当作正常证明。whole_body_status 提供控制权、错误码和急停状态。direct_action 标记手动和复位目标，waist 的第二维为 SDK 接口使用的厘米。
5. 顺序以同一设备的 mono_ns 为准。wall_ns 为系统时间。device_stamp_ns 为消息头，可能为零。跨设备需核对 clock_status、clock_step 和实际时钟偏差。独立的 Orin 消息没有 PC 内部 command_id，需结合时间、指令值与顺序比对。

## 保留及限制

每段约 10 秒或 32 MiB，写入中为 .part，完成后为 .jsonl。错误、状态变化中的故障或控制权丢失、已见反馈话题中断超过 500 ms、反馈时间戳倒退或停滞、轨迹末点停留及可疑跟踪偏差会触发优先保留。tracking_suspect 是诊断提示，比较同侧偏差最大的关节，偏差至少 0.05 rad 且约 0.5 秒位置变化不超过 0.002 rad，并要求近 0.2 秒内有目标。它无法单独诊断硬件，也不会改变控制行为。

同一 run 目录下的进程共享触发标记，约前 60 秒到后 30 秒按整段标为 .keep.jsonl。PC、服务端独立目录及 Orin 之间不跨机传递触发。目录共享的已封段文件软上限为 PC 2 GiB、Orin 512 MiB。新近数据和事件段优先，空间不足时旧事件仍会轮换。空闲不足 256 MiB 时采集器停止写入。已导出的 tar 不参与轮换。长时间运行建议及时导出。采集器不改变防护阈值，也不会自动复位。

## 左右臂停跟诊断（schema 3）

推理机新进程自动使用新版记录器。机器人上执行更新时，在推理机运行
`bash scripts/g1_diagnostics/orin.sh install`。只重启用户级采集服务。
如果 Linger=no，最后一个登录会话退出后服务可能停止。复现前保持机器人登录会话并核对 status 的目录、最新写入时间和订阅话题。

- `arm_window` 每约 50 ms 记录最近 240–300 ms 的双臂变化范围、最大误差、关节编号（单臂从 1 开始）、指令数以及最近指令年龄，使用同一主机的单调时钟。旧 `tracking_suspect.joint` 仍为双臂从 0 开始的索引。
- 窗口内至少 5 次新指令，某臂目标跨度超过 0.015 rad、实际跨度小于 0.005 rad、最大误差超过 0.05 rad，连续 3 个窗口符合时标记 `arm_stall_suspect`。可标记单臂或双臂，重复标记至少间隔 3 秒。它只用于保存现场，不能证明控制器触发保护。无新指令时检查 `command_idle`、`command_resumed` 和话题间隔，正常暂停也可能出现这些事件。
- `arm_state_change` 记录每侧关节使能、状态、错误码及机械臂、力传感器状态变更。异常变更标记为 `arm_state_change_fault`。日志在各主机分别滚动，触发后优先保留本机约前 60 秒和后 30 秒，在空间限制下仍会轮换。
- `hal.txt` 显示文件源可读性，`journal.txt` 显示系统日志状态，`processes.txt` 显示进程信息，`interfaces.txt` 保存驱动配置引用和消息字段。配置引用不代表实际加载。采集从启动时的文件末尾开始，读取可用的 hal 和 fault_manager INFO/WARNING/ERROR 及两者的 journal，可能有重复。单行分段上限 8192 字节。VR 超时单列计数，关键词命中 `controller_alert` 仅供检索。采集器看不到未公开的驱动返回值或控制器确认。
- `bash scripts/g1_diagnostics/orin.sh collect` 只拉取已关闭分段。现场允许时，待触发后约 45 秒再取回可覆盖后续分段。然后运行 `.venv/bin/python scripts/g1_diagnostics/report.py logs/orin/文件名.tar`。历史归档也可用 `.venv/bin/python scripts/g1_diagnostics/replay_arm.py logs/orin/文件名.tar` 重算停跟标记。回放时间取自机器人日志，按推理机时区显示，未校正主机间时钟差。
