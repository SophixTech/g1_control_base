下面命令切换机器人模式并尝试启动通信桥（forwarder）：

```bash
cd /home/bjtc/SophixNew/Project/lingbot-v2/CrossbeltFeed/g1_control_base_rtc
hardware/g1/g1_enter_copilot.sh --execute --confirm SWITCH_FROM_VR_TO_COPILOT
```

如果没有forwarder，在单独终端运行并保持打开：

```bash
cd /home/bjtc/SophixNew/Project/lingbot-v2/CrossbeltFeed/g1_control_base_rtc
hardware/g1/ros_env_wrapper.sh start
```

LingBot V2 速度0.8

  cd /home/bjtc/SophixNew/Project/lingbot-v2/CrossbeltFeed/g1_control_base_rtc

  scripts/run_lingbot_v2_server.sh \
    --model_path /home/bjtc/models/CrossbeltFeed/ckpt/global_step_31000_fp32 \
    --norm_path /home/bjtc/models/CrossbeltFeed/ckpt/global_step_31000_fp32/norm_stats.json \
    --chunk_size 50 \
    --num_denoising_step 10


启动客户端
cd /home/bjtc/SophixNew/Project/lingbot-v2/CrossbeltFeed/g1_control_base_rtc
scripts/run_lingbot_v2_g1_client.sh
