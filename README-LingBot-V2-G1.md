# LingBot V2 在 G1 上部署

Open-RAIL 新增独立模型类型 `lingbot_v2`，对应相邻目录 `ORI-lingbot-vlaV2` 的 Qwen3-VL 版本。旧 LingBot、ECOT、ORI、NEWARTI 的模型入口保持原样。模型交替使用，切换时停止旧服务并启动新服务；ZMQ 继续使用 5566。

## CrossbeltFeed 本地目录

本项目旁边的 `ORI-lingbot-vlaV2` 来自官方源码 <https://github.com/Robbyant/lingbot-vla-v2>。`models/Qwen3-VL-4B-Instruct` 保存推理加载器所需的 Qwen3-VL 配置、处理器和 tokenizer 文件；推理时模型权重由微调 `hf_ckpt` 提供。`models/lingbot-vla-v2-6b` 是官方发布的基础权重。启动脚本会自动查找源码和 Qwen3-VL 资源。基础权重尚未针对本项目的 `package_a2d` 数据训练，不能直接作为下方的 `--model_path` 使用；该参数仍需指向匹配 G1 任务的微调 `hf_ckpt`，并提供同次训练的 `--norm_path` 和 `lingbotvla_cli.yaml`。

目录应为：

```text
CrossbeltFeed/
├── g1_control_base/
├── ORI-lingbot-vlaV2/
└── models/
    ├── Qwen3-VL-4B-Instruct/
    └── lingbot-vla-v2-6b/
```

当前已从官方 ModelScope 发布源取得 `lingbot-vla-v2-6b` 的六片权重，并逐片核对发布方 SHA256。Qwen3-VL 目录只放配置、处理器和 tokenizer；V2 推理加载器并不从该目录读取 Qwen 权重。V2 源码的 `.venv` 已安装 PyTorch 和 FlashAttention2。Open-RAIL 的客户端 `.venv` 已安装项目依赖，并从本机旧环境恢复 GDK 1.5.0 Python 模块及其配套库；仅验证了离线导入，未做机器人通信。当前目录没有厂商 wheel 和机器人 SSH 私钥，重建客户端环境需要另行取得完整安装包。

## 启动

本机已有 **V2 在 package_a2d 上训练的 step31000 FP32 导出**，原始文件位于 `/home/bjtc/models/CrossbeltFeed/ckpt/global_step_31000_fp32`，归一化文件是其中的 `norm_stats.json`。`../deployments/crossbeltfeed_step31000` 通过符号链接引用原始文件，并将原版 `train.yaml` 放在加载器要求的 `lingbotvla_cli.yaml` 路径。部署时使用该目录中的 `hf_ckpt`。不要把旧 ORI 权重或官方基础权重传给 G1 适配器。

```bash
scripts/run_lingbot_v2_server.sh \
  --model_path ../deployments/crossbeltfeed_step31000/checkpoints/global_step_31000/hf_ckpt \
  --norm_path ../deployments/crossbeltfeed_step31000/checkpoints/global_step_31000/hf_ckpt/norm_stats.json \
  --chunk_size 50 \
  --num_denoising_step 10
```


原生 V2 loader 从 `hf_ckpt` 向上三级读取训练配置，目录应为：

```text
run/
├── lingbotvla_cli.yaml
└── checkpoints/
    └── global_step_10000/
        └── hf_ckpt/
            └── *.safetensors
```

该 YAML 的 `model`、`train`、`data` 必须来自此次训练，不能用示例配置或 V1 训练 YAML 替代。完整目录迁移时保留这个结构。`--chunk_size` 支持 25、50，必须等于训练时的动作长度。

启动脚本默认使用：

- 源码：相邻的 `ORI-lingbot-vlaV2`；可用 `LINGBOT_V2_REPO_PATH` 覆盖。
- Python：V2 源码目录内的 `.venv/bin/python`；可用 `LINGBOT_V2_PYTHON` 覆盖。
- Qwen3 资源：相邻的 `models/Qwen3-VL-4B-Instruct`；可用 `QWEN3VL_PATH` 覆盖。

准备好 G1 硬件通信环境后，另一个终端启动客户端：

```bash
scripts/run_lingbot_v2_g1_client.sh
```

网页地址为 `http://127.0.0.1:9002`，客户端配置是 `conf/lingbot_v2_package.yaml`。启动网页不会自动切换机器人模式。2026-11-02 已按 ORI V1 当前部署 YAML 对齐：`rdm.mode=async`、块内 `fitting`、块间 `smooth_velocity`，speed=1.3、wait_time=10 ms、控制周期=3.75 ms。启用左臂保持和夹爪零阶保持，关闭右夹爪四次方映射，夹爪延迟=0 点、下发分频=9。左臂 Default 使用 `robot_pose_20261102_211041.txt` 的前七个关节角，腰部 Default 高度为 46.677994 cm。

V2 配置是独立副本，之后编辑 V1 不会自动影响 V2。除独立的任务 JSON 路径和录制目录 `data/lingbot_v2_package` 外，其余 YAML 参数均与此次 V1 文件一致，包括记录 action_shape=22（记录器会对较短动作补零）。这只是客户端配置对齐，V2 的模型源码、Python 环境、权重、归一化和图像预处理实现仍由 V2 入口负责。重启客户端后加载；修改配置本身不会发送机器人运动指令。

`conf/lingbot_v2_package_language.json` 已按此次训练的 `data.task_prompt` 改为 `Cross-belt sorter feeding`。图像默认 `--image_profile original`；仅当该 checkpoint 使用对应裁剪数据训练时，选择 `--image_profile crop_1016`。

此 checkpoint 的 `right_arm_loss_only=false`，但客户端 `hold_left_arm=true`，执行时会覆盖模型输出的左臂七维。确认本体任务是否需要左臂运动后再决定是否关闭保持。录制配置的 `action_shape=22` 是客户端录制布局，模型输出仍为 16 维。原始 `train.yaml` 中的 `/Data/...` 是训练机路径；启动脚本通过 `QWEN3VL_PATH` 覆盖 tokenizer 路径，并通过 `--norm_path` 覆盖统计路径。

本机 RTX 4090 使用该 step31000 权重及合成观测完成离线推理：加载约 30 秒，GPU 峰值约 13.02 GB，输出为有限的 `(50, 16)`。预热后每档连续 12 次推理，中位耗时：10 步约 333 ms（3.0 Hz）、5 步约 191 ms（5.2 Hz）、3 步约 133 ms（7.5 Hz）。这些是模型适配器单进程吞吐，不包含相机采集、ZMQ 和客户端调度；降低去噪步数的动作质量尚未验证。可用 `--num_denoising_step 5` 做下一档速度试验，保持 `--chunk_size 50` 与训练配置一致。

官方公开部署示例启用 `torch.compile`，并报告 RTX 4090D、10 步去噪约 130 ms/次。本机用同一 step31000 权重和一组真实三路相机观测按官方方式编译，首次调用约 96 秒，后续 3 次为 144、144、146 ms，输出均有限；此前同一适配器未编译时约 330 ms。启动时添加 `--use_compile` 可启用该路径，默认关闭以避免首次编译开销。编译缓存命中情况、不同画面尺寸和持续真实观测下的性能仍需单独验证。

只读采集真实三路相机（头部 1280×800、双腕各 848×480）和 20 维状态后，连续推理 22 组不同观测：10 步的稳定中位耗时约 381 ms（2.63 Hz）；5 步约 221 ms（4.52 Hz）；3 步约 138 ms（7.26 Hz）。分段计时显示 10 步时动作预测重复计算约 282–286 ms，输入准备约 3 ms。此测试没有下发动作，也未测正式客户端的 JPEG、ZMQ 和轨迹融合开销。设备时间戳与 PC 时间相差约 22 天；虽然各流内部连续，现有通信检查的 0.5 秒绝对时间新鲜度判定仍会失败。不要因此把该检查视为通过。

日常启动先在 Open-RAIL 根目录确认 `ip route get 10.42.0.101` 指向实际接机器人的网卡。这个 PC 曾同时给 `eno2.10` 和 USB 网卡配置 `10.42.0.100`，误选 `eno2.10` 会导致 ARP 失败。只读检查用 `hardware/g1/g1_check_communication.sh`。编译模式在上述服务命令末尾加 `--use_compile`，保持 `--num_denoising_step 10`；首次编译会明显较慢，应在计时前完成预热。模型端测试可独立运行，无需启动 G1 客户端。

## V2 适配具体做了什么

1. 使用原生 `deploy.lingbot_vla_v2_policy.LingbotVLAv2Server`。通过 `chunk_ret=True`，每次观测都重新推理并返回完整动作块；避免原生逐点缓存模式反复返回旧块中的单点。
2. 三路 RGB 和当前状态传给 V2 原生图像处理、FeatureTransform 和模型。只提供当前观测；不需要客户端提供未来帧。`num_denoising_step` 设置原生模型的 `config.num_steps`。
3. 机器人映射位于 `server/models/lingbot_v2/package_a2d.yaml`，不依赖旧模型仓库的机器人配置。原始 16 维顺序是左臂 7、右臂 7、左夹爪、右夹爪。
4. 按官方默认 55 维布局，夹爪位于内部 `[28:30)`，不能直接截取前 16 维。使用原生 `FeatureTransform.unapply` 去除补零、反归一化、恢复原始 16 维；手臂恢复绝对角度，夹爪保持绝对值。适配器不会再次叠加当前关节角度。
5. V2 原生映射默认 `relative_type=quaternion_local`，适用于末端位姿。这里显式设置手臂 `relative_type: null`，使用关节角度的加减，避免把关节角当成四元数处理。训练侧 package_a2d 映射也应使用相同设置。
6. 统计文件必须与 V2 训练一致。原生转换支持其训练配置指定的归一化方式；不自动复用旧模型的统计或夹爪映射。

服务只允许一个推理线程，避免同一策略实例的缓存被并发请求修改。客户端仍然异步执行当前轨迹，因此单个推理线程不意味着串行的“执行完再推理”。

## 验证范围

### RTC 实验分支

`experiment/rtc-v2` 独立 worktree 包含默认关闭的 RTC 接线。`conf/lingbot_v2_package.yaml` 中的 `rtc.enabled: false` 保持部署基线行为。若做离线实验，服务端需设置 `LINGBOT_V2_REPO_PATH=../worktrees/lingbot-v2-rtc`（使用绝对路径更稳妥），以加载同名模型实验分支；仅使用官方源码目录无法识别 RTC 输入。客户端在控制线程运行时才会使用已成功提交的命令历史和当前拟合轨迹，按 `expected_latency_s` 推算新动作块的已知前缀，并发送到模型。模型侧按本 checkpoint 的映射和统计把 16 维绝对动作转换到内部 55 维去噪空间，输出前缀再恢复为原始值。

当前仅完成离线真实观测与 checkpoint 的约束验证，前两步输出与传入前缀完全相同；没有实机控制验证。未来轨迹是按本机时间推算的计划值，不是机器人反馈或动作接受确认。`expected_latency_s` 应先以编译预热后的端到端延迟校准；目前的 0.16 秒是实验起点，不是验收值。启用前还需验证编译模式、时间戳对齐及新旧块衔接。

新增离线测试覆盖模型配置隔离、连续观测返回新块、时间戳保留、输出形状、原生 `chunk_ret` 行为，以及 CPU 上的原生 55→16 维动作逆变换。后者用不同的手臂/夹爪值验证夹爪槽位，并验证手臂仅叠加一次当前状态。

```bash
../ORI-lingbot-vlaV2/.venv/bin/python -m pytest -q tests/test_lingbot_v2_adapter.py
```

已加载真实 V2 checkpoint，并用真实三路相机及关节观测运行只读 GPU 推理；尚未下发动作或验证闭环控制。编译路径已在固定真实观测上验证，尚未测持续变化的真实观测。V2 适配测试 7/7 通过。本次已有回归测试中的 `test_lingbot_newarti_adapter.py::test_training_prompts_match` 失败：现有 NEWARTI 指令配置已改成多条，与该测试要求的一条训练指令不符；未改动此配置。
