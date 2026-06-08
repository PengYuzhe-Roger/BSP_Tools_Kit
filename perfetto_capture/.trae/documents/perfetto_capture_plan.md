# Perfetto Trace 抓取脚本实现计划 v4

## 一、背景与调研结论（实机 RK3588 验证）

| 项                            | 值                                      |
| ---------------------------- | -------------------------------------- |
| 设备                           | ATK-DLRK3588（RK3588）                   |
| Android                      | 13                                     |
| perfetto                     | v25.0 `/system/bin/perfetto`           |
| adb                          | v35.0.2（Linux 主机 PATH 可用）              |
| shell 用户                     | uid=2000(shell), gid=3012(readtracefs) |
| tracefs                      | `/sys/kernel/tracing` 已挂载，shell 可读可写   |
| `/data/misc/perfetto-traces` | shell 可写（drwxrwx-wx root:shell）        |

**RK3588 perfetto 已注册的 data sources**（`perfetto --query`）：

```
android.gpu.memory
android.heapprofd / android.java_hprof / android.java_hprof.oom
android.log
android.power
android.surfaceflinger.frame / frametimeline
linux.ftrace      (含 atrace cats: sched,freq,idle,load,disk,io,irq,binder_driver,
                   binder_lock,pagecache,memory,memreclaim,regulators,thermal,workq,sync...)
linux.inode_file_map
linux.perf
linux.process_stats
linux.sys_stats
linux.sysfs_power
linux.system_info
```

可用 ftrace group：`sched, cpufreq_interactive, binder, block, ext4, f2fs, devfreq, drm, gpu_mem, iommu, irq, kmem, mali, mmc, oom, pagefault, power, regmap, regulator, thermal, workq, writeback, xhci-hcd ...`。

> **关键**：RK3588 的 `cpu_frequency`/`cpu_idle` 在 `cpufreq_interactive` group，不是通用 Android 文档里的 `power` group。`base.pbtx` 按实机 group 名写。

## 二、目录结构（Python / Bash 双版本）

```
perfetto_capture/
├── README —— 不自动生成
│
├── py/                             # Python3 版本
│   ├── perfetto_capture.py         # 单文件 CLI（stdlib only）
│   └── configs/
│       └── base.pbtx               # 【本次唯一 config】基础通用模板
│
└── sh/                             # Bash 版本
    ├── perfetto_capture.sh         # Bash CLI（依赖 adb + 标准 util-linux）
    └── configs/
        └── base.pbtx               # 同 py/configs/base.pbtx（同一内容，分放）
```

> 为什么 configs 各自放一份而不是 symlink：Bash 脚本要自包含，便于拷贝到任意主机后直接跑；Python 版同理。两份内容完全相同，修改以 py 版为源，sh 版复制。

> 后续场景 config（`sched_switch.pbtx` 等）按需在两边同步新增。

## 三、`base.pbtx` 通用模板（py/configs 与 sh/configs 各一份）

**定位**：能在 RK3588 + Android 13 直接跑出有意义的 trace，覆盖最常见事件族。追求"抓到就有用"，**不是追求全**。

```protobuf
buffers { size_kb: 65536 }
buffers { size_kb: 8192 }

data_sources {
  config {
    name: "linux.ftrace"
    ftrace_config {
      atrace_categories: "sched"
      atrace_categories: "freq"
      atrace_categories: "idle"
      atrace_categories: "disk"
      atrace_categories: "io"
      atrace_categories: "irq"
      atrace_categories: "binder_driver"
      atrace_categories: "binder_lock"
      atrace_categories: "memory"
      atrace_categories: "pagecache"
      atrace_categories: "thermal"
      atrace_categories: "workq"
      atrace_categories: "load"
      atrace_categories: "sync"

      ftrace_events: "sched/sched_switch"
      ftrace_events: "sched/sched_wakeup"
      ftrace_events: "sched/sched_wakeup_new"
      ftrace_events: "sched/sched_blocked_reason"
      ftrace_events: "sched/sched_cpu_hotplug"
      ftrace_events: "sched/sched_process_exec"
      ftrace_events: "sched/sched_process_fork"
      ftrace_events: "sched/sched_process_exit"

      ftrace_events: "cpufreq_interactive/cpu_frequency"
      ftrace_events: "cpufreq_interactive/cpu_idle"

      ftrace_events: "binder/binder_transaction"
      ftrace_events: "binder/binder_transaction_received"
      ftrace_events: "binder/binder_alloc_new_buf"
      ftrace_events: "binder/binder_lock"
      ftrace_events: "binder/binder_unlock"

      ftrace_events: "block/block_rq_issue"
      ftrace_events: "block/block_rq_complete"

      ftrace_events: "ext4/ext4_ext_writepage"
      ftrace_events: "f2fs/f2fs_write_begin"

      ftrace_events: "thermal/thermal_zone_temperature"
      ftrace_events: "devfreq/devfreq_transition"

      symbolize_ksyms: true
      disable_synthetic_trace: false
    }
  }
}

data_sources {
  config {
    name: "linux.process_stats"
    process_stats_config {
    }
  }
}

data_sources {
  config {
    name: "linux.sys_stats"
    sys_stats_config {
    }
  }
}

data_sources {
  config {
    name: "android.log"
    android_log_config {
    }
  }
}

write_into_file: true
file_name: "/data/misc/perfetto-traces/trace.pb"
duration_ms: 10000
```

## 四、Python 版本（py/perfetto\_capture.py）

### 4.1 依赖

* Python 3，stdlib only（`argparse`, `subprocess`, `time`, `os`, `re`, `datetime`, `shutil`, `pathlib`, `tempfile`, `sys`）

* `adb` 在 PATH

### 4.2 CLI 接口

```
python3 py/perfetto_capture.py [OPTIONS]

options:
  -s, --serial       adb serial（多设备时必填）
  -o, --outdir       本地输出目录（默认 ./traces/<YYYYMMDD_HHMMSS>）
  -n, --name         trace 文件名 stem（默认 perfetto_<preset>）
  -d, --duration     时长秒，float 允许（默认 10）
  -p, --preset       config 预设 → configs/<preset>.pbtx（默认 base）
  -c, --config       自定义 .pbtx 绝对路径（最高优先级）
  --no-pull          只在设备跑，不 pull
  --no-cleanup       不删除设备临时文件和 trace.pb
  -v, --verbose      打印完整 adb 命令
  --dry-run          只打印最终 config 和命令，不执行

exit: 0 OK / 1 参数或 adb 错误 / 2 trace 产物为空
```

### 4.3 执行流程

```
1) argparse 解析
2) adb 可用性检查（adb 二进制 / 设备在线 / perfetto 在设备上）
3) 确定 config：-c > -p > 默认 base；用正则替换 duration_ms
4) --dry-run 时：打印最终 config + adb 命令，exit 0
5) 否则：
   a) 本地写临时 .pbtx（已 patch duration）
   b) adb push 到 /data/local/tmp/perfetto_cfg.pbtx
   c) adb shell rm 旧 trace.pb
   d) adb shell "perfetto -c ... --txt -o /data/misc/perfetto-traces/trace.pb" 阻塞等待
   e) stat 检查产物大小，为 0 则 exit 2
   f) adb pull 到 <outdir>/<name>.perfetto-trace
   g) 清理（--no-cleanup 跳过）
6) 打印产物路径 + 提示 ui.perfetto.dev
```

## 五、Bash 版本（sh/perfetto\_capture.sh）

### 5.1 依赖

* bash（4.4+）

* adb 在 PATH

* `awk`（几乎所有平台自带）

### 5.2 CLI 接口（与 Python 版一致，保证用户心智负担最低）

```
bash sh/perfetto_capture.sh [OPTIONS]

options:
  -s SERIAL         adb serial
  -o OUTDIR         本地输出目录（默认 ./traces/<YYYYMMDD_HHMMSS>）
  -n NAME           trace 文件名 stem（默认 perfetto_<preset>）
  -d DURATION_SEC   时长（默认 10）
  -p PRESET         config 预设（默认 base）
  -c CONFIG         自定义 .pbtx 路径（最高优先级）
  --no-pull
  --no-cleanup
  -v                verbose
  --dry-run

exit: 0 / 1 / 2  语义同 Python 版
```

### 5.3 Bash 核心流程

```
set -euo pipefail

# parse args：短参 getopts + 长参手写 case 遍历
# patch_duration：awk 精准替换 duration_ms: N 为 duration_ms: <ms>
# 本地用 mktemp 生成临时 pbtx 文件
# adb push 到 /data/local/tmp/perfetto_cfg.pbtx
# adb shell rm 旧 trace.pb
# adb shell "perfetto -c ... --txt -o /data/misc/perfetto-traces/trace.pb" 阻塞
# stat -c %s 检查产物，为 0 → exit 2
# adb pull 到 <outdir>/<name>.perfetto-trace
# rm 临时文件 + 设备端 trace（--no-cleanup 跳过）
```

> Bash 版选择理由：某些嵌入式 / CI 主机可能没 Python3，但 adb 总有。

## 六、本次实现范围（严格）

1. `py/perfetto_capture.py`（单文件，Python3，stdlib only）
2. `py/configs/base.pbtx`
3. `sh/perfetto_capture.sh`（单文件，Bash，`chmod +x`）
4. `sh/configs/base.pbtx`（py 的副本）
5. `GetDiagnostics` 对 Python 文件做静态检查
6. **实机验证由用户手动进行**

**明确不在本次做**：后续场景 config、shell 包装器、detach 后台模式、boot 重启抓 trace。

## 七、你手动验证的方式（建议步骤）

```bash
# 1) dry-run 看最终 config 对不对
python3 py/perfetto_capture.py -d 5 -v --dry-run

# 2) 实机抓取（Python 版）
python3 py/perfetto_capture.py -d 5 -v

# 3) Bash 版
bash sh/perfetto_capture.sh -d 5 -v

# 4) 打开产物
ls -lh traces/*/perfetto_base.perfetto-trace
# 拖到 https://ui.perfetto.dev
```

## 八、风险处理

| 风险                                    | 处理                                                              |
| ------------------------------------- | --------------------------------------------------------------- |
| RK3588 特殊 `cpufreq_interactive` group | base.pbtx 按实机 group 名写，不用 `power/cpu_frequency`                 |
| Bash patch\_duration 正则不如 Python 灵活   | 用 awk 只匹配 `duration_ms:` 行，Android perfetto textproto 此字段总是独立一行 |
| Bash 版跨平台                             | 只依赖 bash+adb+awk；不依赖 Linux 专有特性，macOS 也能用                       |
| 临时文件                                  | Python 用 `tempfile.NamedTemporaryFile`；Bash 用 `mktemp`，push 完即删 |
| 多设备未传 `-s`                            | 两个版本统一行为：列出设备并报错退出                                              |

