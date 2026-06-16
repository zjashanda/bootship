# bootship

'用于 D:\revolution4s\obu\bootship 项目的 OBU/I2S 录音压测与音频质量分析 skill：支持朝歌、创维、长虹多设备方案，设备侧 tinyplay/tinycap 播录音，串口日志留证，上下电队列，/data/record 与 U 盘分桶管理，Windows ASIO/XMOS 本地录音链路，以及空白音频、数据缺失、通道错乱、隐藏质量问题、Synology 下载校验和固件对比报告。'

## Skill layout

- `.gitignore`
- `analyze_pcm.py`
- `analyze_pcm_v2.py`
- `analyze_single_pcm.py`
- `devices.txt`
- `record/analyze_chuangwei_fw0508_i2s.py`
- `record/analyze_fw0511_i2s_report.py`
- `record/analyze_fw0525_empty_loss.py`
- `record/analyze_fw0601_audio.py`
- `record/analyze_fw0601_hidden_issues.py`
- `record/download_synology_changhong.py`
- `record/generate_changhong_current_i2s_review_report.py`
- `record/generate_changhong_firmware_compare_report.py`
- `record/generate_changhong_mail_body_report.py`
- `record/wait_validate_analyze_changhong.py`
- `SKILL.md`
- `tools/xmosRecord/record_asio_pcm.cmd`
- `tools/xmosRecord/record_asio_pcm.exe`
- `tools/xmosRecord/record_asio_pcm.ps1`
- `tools/xmosRecord/record_asio_pcm.py`
- `tools/xmosRecord/run_changhong_quad_record_check.py`
- `tools/xmosRecord/run_dual_independent_usb_record_stress.py`
- `tools/xmosRecord/run_dual_usb_record_stress.py`
- `tools/xmosRecord/run_host_tinyplay_tinycap_once.py`
- `tools/xmosRecord/run_power_cycle_playback_loop.py`
- `tools/xmosRecord/run_power_cycle_record_loop.py`
- `tools/xmosRecord/run_power_cycle_record_once.py`
- `tools/xmosRecord/run_power_cycle_tinycap_loop.py`
- `tools/xmosRecord/run_power_cycle_tinycap_once.py`
- `tools/xmosRecord/run_usb_record_stress.py`
- `tools/xmosRecord/run_xmos_record_task.py`
- `yaceyunxing.txt`

## Install the skill

Copy this folder into:

```text
~/.codex/skills/bootship
```

Then restart Codex.

## Usage and workflow

## 支持能力总览

当前仓库定位为 OBU/I2S 设备录音压测与音频质量分析工具集。处理相关任务时，优先按本节选择入口，再结合后续方案细则执行。

### 设备侧播录音压测

- 默认使用设备侧 `tinyplay` / `tinycap` 执行播音和录音，不默认使用 Windows USB 声卡、ASIO 或 XMOS 本地录音。
- 支持单设备完整链路：持续串口日志、上下电、等待 shell 恢复、清理声卡、播音、录音、`sync`、文件大小和格式校验。
- 支持压测循环：固定次数、跑到指定时间、每轮终端进度输出、异常记录、重试统计和 summary 汇总。
- 支持录音分桶：默认写入 `/data/record/<时间戳目录>`，单目录最多 100 条；也支持用户要求时阶段性复制到 U 盘。
- 支持空间保护：任务开始和每 10 条录音检查 `/data` 剩余空间，低于 1GiB 时停止并写入停止原因。

### 多设备和上下电队列

- 支持朝歌方案：默认 16kHz / 8 通道 / 16-bit / 50 秒，流程为 `stop iflytek_audio_middleware`、`tinyplay /data/sao40s.wav &`、`tinycap ... -r 16000 ...`。
- 支持创维方案：固定 48kHz / 8 通道 / 16-bit，流程为 `stop audioserver`、`tinymix -D 0 0 110`、`tinyplay -D 0 -d 2`、`tinycap -D 0 -d 2 ... -r 48000 ...`。
- 支持朝歌 + 创维双设备压测：两台设备各自独立循环，共享上下电串口队列，某一台失败不阻塞另一台继续。
- 支持长虹四设备压测：四台长虹设备独立 CSK/上位机串口，共享上下电队列，录音前等待 `/mnt/media_rw/sda1` 真实挂载。
- 支持每台设备独立配置日志串口、命令串口、上下电串口、switch 编号、采样率、录音目录、复制目录和期望文件大小。

### 串口日志和结果留证

- 日志串口必须先于任何上下电动作启动，并持续记录到任务结束。
- 三类串口日志分文件保存：日志/CSK 串口、命令/上位机串口、上下电控制串口。
- 每轮写入 `[RECORD_TAG]`，必要时写入 `[POWER_TAG]`，确保录音文件、轮次和上下电证据可追溯。
- 任务目录保留 `tool.log`、`terminal.log`、`summary.json`、`summary.jsonl`，异常时保留 `errRecord.txt`。
- 串口等待逻辑必须使用绝对 cursor，长时间压测时避免 buffer 截断后误判 shell 未恢复。

### U 盘和设备侧录音管理

- 默认先写设备侧 `/data/record`，不直接写 U 盘，避免 U 盘未落盘或挂载未就绪导致文件截断。
- 用户要求复制到 U 盘时，必须先探测真实挂载点，不能假设固定为 `/mnt/media_rw/DA0A-232B` 或 `/mnt/media_rw/sda1`。
- 支持每 100 条复制到 U 盘 `record/<同名分桶>`，复制后 `sync` 并复查数量和每条大小。
- 只有 U 盘目标数量和字节数全部校验通过后，才允许删除 `/data/record` 源分桶。
- 若任务中途切换到“每 100 条复制一次”，第一次触发时必须先全量复制并校验旧分桶。

### Windows ASIO / XMOS 本地录音

- 仓库保留 Windows 本地录音链路，入口包括 `tools/xmosRecord/record_asio_pcm.py`、`.ps1`、`.cmd` 和历史 `.exe` 包装。
- 默认 ASIO 设备名为 `iFlyRec USB Audio ASIO Driver`，默认格式为 48kHz / 8 通道 / 16-bit。
- 支持列出输入设备、检查目标格式、固定时长录音和连续录音。
- 支持上下电后设备播放，Windows 侧录音，并与模板 PCM 做时长、大小、通道 RMS、活跃窗口等对比。
- 该链路只在用户明确要求 Windows USB 声卡、ASIO、XMOS 本地录音或模板对比时使用；常规压测仍走设备侧命令录音。

### 音频质量分析和报告

- 支持 WAV / PCM / RAW 音频批量扫描，优先读取 RIFF/WAVE 头，无头文件按目录口径兜底。
- 支持空文件、空音频、近空白录音、WAV 头异常、data size 截断、整帧对齐异常检查。
- 支持 8 通道 RMS、峰值、均值、非零比例、静音区域、分段 RMS 和通道活跃区间统计。
- 支持数据缺失检测：整通道缺失、中间局部缺失、短时缺失段、缺失比例计算和删除候选清单。
- 支持通道错乱候选检测：排除空白/缺失后，重点检查 1、2 通道信息是否跑到 7、8 通道，同时前 1-6 通道仍有连续回采。
- 支持隐藏质量问题复查：削顶/饱和、DC 偏置、异常低/高音量、通道 RMS 离群、通道相关性异常、标记位形态异常。
- 支持输出 CSV、JSON、Markdown 和 HTML 报告，并可按用户要求归档异常音频或删除明确异常文件。

### 数据下载、固件和报告辅助

- 支持 Synology FileStation 递归下载，账号密码从环境变量读取，输出 manifest、下载结果、summary 和进度 JSON。
- 支持等待下载完成后校验 manifest，并继续扫描本地长虹音频数据丢失候选。
- 支持长虹新旧固件 I2S 对比报告，包含通道形态、通道错乱候选、局部多通道丢数据和示例波形/频谱图。
- 当前工作区 `fw/` 目录保存历史固件二进制归档，可按用户要求读取、列出、计算大小或参与报告说明；发布 skill 时不要默认上传运行日志和大批量录音数据。

### 常用脚本入口

| 场景 | 脚本 |
| --- | --- |
| 单次设备侧 tinyplay/tinycap 链路 | `tools/xmosRecord/run_power_cycle_tinycap_once.py` |
| 单设备设备侧循环压测 | `tools/xmosRecord/run_usb_record_stress.py` |
| 双设备共享上下电压测 | `tools/xmosRecord/run_dual_usb_record_stress.py` |
| 双设备独立循环、共享上下电队列 | `tools/xmosRecord/run_dual_independent_usb_record_stress.py` |
| 长虹四设备共享上下电队列 | `tools/xmosRecord/run_changhong_quad_record_check.py` |
| Windows ASIO 本地录音 | `tools/xmosRecord/record_asio_pcm.py` |
| Windows 录音 + 模板对比 | `tools/xmosRecord/run_xmos_record_task.py` |
| 单文件/小批量 PCM 深度分析 | `analyze_single_pcm.py`、`analyze_pcm_v2.py`、`analyze_pcm.py` |
| 批量空白/缺失/通道错乱分析 | `record/analyze_fw0525_empty_loss.py`、`record/analyze_fw0601_audio.py`、`record/analyze_fw0511_i2s_report.py` |
| 隐藏质量问题复查 | `record/analyze_fw0601_hidden_issues.py` |
| Synology 下载与校验 | `record/download_synology_changhong.py`、`record/wait_validate_analyze_changhong.py` |
| 长虹固件对比/邮件报告 | `record/generate_changhong_firmware_compare_report.py`、`record/generate_changhong_mail_body_report.py`、`record/generate_changhong_current_i2s_review_report.py` |

## 固定约束

- 每次开始工作先读取并维护当前目录 `plan.md`；没有就创建。
- 本 `SKILL.md` 必须以中文为主，保存为 UTF-8，不能乱码；更新时不能删除有用历史信息。
- 当前项目根目录：`D:\revolution4s\obu\bootship`。
- 压测使用设备侧命令录音，不使用 Windows USB 声卡、ASIO 或 XMOS 本地录音，除非用户明确要求。
- 压测分两套设备方案：设备A叫`朝歌`，方案名`朝歌方案`；设备B叫`创维`，方案名`创维方案`。
- 三类串口不硬绑定：每次压测开始前必须同步本轮`日志串口`、`命令串口`、`上下电串口`和`switch编号`；如果用户未更新，则使用该方案默认配置。
- 所有录音结果默认先保存到设备侧 `/data/record` 下的时间戳目录，不再默认直接写 U 盘；若用户要求阶段性落 U 盘，按每 100 条复制、`sync`、复查数量和大小，通过后再删除 `/data/record` 源分桶。
- 本地 `record/<task_name>` 只保存串口日志、工具日志、summary、异常记录和脚本副本，不作为音频主存储目录。

## 默认配置

| 设备 | 方案 | 日志串口默认值 | 命令串口默认值 | 上下电串口默认值 | switch默认编号 | 默认采样率 |
| --- | --- | --- | --- | --- | --- | --- |
| 朝歌 | 朝歌方案 | `COM14@921600` | `COM13@115200` | `COM15@115200` | `4` | `16000` |
| 创维 | 创维方案 | `COM10@921600` | `COM8@921600` | `COM15@115200` | `4` | `48000` |

- `switch编号`用于拼接上下电命令：`uut-switch<编号>.off` 和 `uut-switch<编号>.on`。
- 不同设备后续可能使用不同 switch 编号；每次任务开始时必须同步确认，未指定时才使用默认编号。
- 任务启动时必须把本轮实际配置打印到终端，并写入 `tool.log`、`summary.json` 和 `plan.md`。

## 串口日志硬规则

- 日志串口必须在任务开始第一步启动，先于任何上下电动作。
- 串口日志必须持续记录到任务结束；任务未结束前不得主动关闭、重启或切换日志串口。
- 不能按轮次打开/关闭日志串口，也不能只在执行命令时临时打开日志串口。
- 日志必须覆盖：下电前、下电、上电、开机日志、shell恢复、清理声卡、播音、录音、校验、任务结束。
- 如果日志串口断开、打开失败或写入失败，必须标记任务异常；不能继续把该任务当作正常压测。
- 串口等待逻辑必须使用单调递增的绝对 cursor（例如 `total_pos/base_pos`），不能用被截断后的 `len(buffer)` 作为 `wait_for_text` 起点；否则长时间压测时 buffer 达到上限后会把新增串口输出切成空串，误判 shell 未恢复。
- 串口内存 buffer 可以保留固定窗口，但截断时必须同步维护窗口起点 `base_pos`；`wait_for_text` 要把绝对 cursor 换算到当前窗口偏移，并在日志/summary 中记录 `base_pos/total_pos/truncate_count` 便于排查。
- 三类串口日志分文件保存，文件名必须带 COM 口和功能，例如：
  - `COM10_创维日志串口.log`
  - `COM8_创维命令串口.log`
  - `COM15_上下电控制串口.log`
  - `COM14_朝歌日志串口.log`
  - `COM13_朝歌命令串口.log`
- 每轮先生成录音名，并在本地串口日志中插入 `[RECORD_TAG]`，内容至少包含设备、方案、轮次、远端录音路径、开始时间。

## 设备侧录音目录规则

- 录音根目录固定为：`/data/record`。
- 每个任务在 `/data/record` 下创建时间戳目录，例如 `/data/record/20260429102000`。
- 单个目录最多保存 100 条录音；满 100 条后创建新的时间戳目录继续保存。
- 录音文件名使用当前时间戳，精确到秒，例如 `20260429102001.pcm`。
- 路径格式统一为：`/data/record/<任务或分桶时间戳>/<录音时间戳>.pcm`。
- 任务执行中如需每 100 条复制到 U 盘，必须先探测实际挂载点，再复制到 U 盘 `record/<同名分桶>`，执行 `sync`，复查 U 盘目标目录 PCM 数量必须等于 100，且每条大小必须等于该设备期望大小；复制校验通过后才允许删除 `/data/record/<同名分桶>` 源录音，复制失败或数量/大小不一致时禁止删除源录音。
- 如果任务中途从旧流程切到“每 100 条复制一次”，第一次触发复制时必须先把设备侧 `/data/record` 下全部 PCM 按原有子目录复制到对应 U 盘 `record/` 下，`sync` 后按相对路径比对源/目标数量和字节数，确认全部一致后才允许清理 `/data/record` 下已复制的 PCM；后续再按 100 条分桶复制。
- 任务结束后如需复制到 U 盘，仍必须先探测实际挂载点，再复制并 `sync`；不要假设 U 盘固定是 `/mnt/media_rw/DA0A-232B` 或 `/mnt/media_rw/sda1`。

## 空间检查规则

- 任务开始前先执行一次：`df -k /data`。
- 每完成 10 条录音后再次执行：`df -k /data`。
- 以 `Available` 字段判断可用空间；小于 `1048576 KiB`（1GiB）时停止当前压测任务。
- 停止原因必须写入 `summary.json`、`tool.log`、`terminal.log` 和 `plan.md`。

## 上下电规则

- 完整压测默认包含上下电；只有用户明确说“不用上下电/只连续录音”时，才能跳过上下电。
- 每次更换设备、串口、switch 编号或重新启动压测前，必须先单独执行一次上下电预检：日志串口和命令/上位机串口必须从下电前开始记录，执行 `uut-switch<编号>.off/on` 后检查两个日志文件都能定位到本轮 `[POWER_TAG]` 和真实重启/恢复相关输出。
- 上下电预检通过标准：上下电控制串口看到对应 `switch_idx<编号>_set: 0/1` 或等效成功返回；日志串口能看到 boot/reboot/init/SYSRDY/Boot Reason 等重启或初始化信息；命令/上位机串口能看到 U-Boot、kernel、init、console/root shell 恢复等重启链路信息。若任一对应串口没有日志，先排查串口映射，不能直接开始正式压测。
- 正式压测每一轮也要把 `[POWER_TAG]` 同步写入日志串口文件和命令/上位机串口文件；COM15 上下电控制日志只作为实际命令与返回的独立证据，不能替代 COM10/COM8 等设备日志证据。
- 每轮上下电命令按本轮 switch 编号生成，例如默认编号 4 时：
  ```text
  uut-switch4.off
  uut-switch4.on
  ```
- `off` 或 `on` 任意一条异常时，必须把 `off + on` 作为一组整体重新执行。
- 日志串口必须从下电前就已经在记录，确保能看到上电后的开机日志。
- 上电后必须等待命令串口 shell 正常通信，并结合日志串口确认设备启动稳定，再开始清理声卡、播音和录音。
- 上下电控制串口本身也必须保存独立日志，记录发送命令、返回结果、重试次数和异常原因。

## 朝歌方案

### 默认串口与参数

- 默认日志串口：`COM14@921600`。
- 默认命令串口：`COM13@115200`。
- 默认上下电串口：`COM15@115200`。
- 默认 switch 编号：`4`，但每次任务开始时可被用户覆盖。
- 默认录音采样率：`16000`。
- 除非用户额外声明使用 `48000`，朝歌方案一律按 `16000` 执行。

### 朝歌每轮流程

1. 日志串口先启动并持续保存。
2. 生成本轮录音路径，写入 `[RECORD_TAG]`。
3. 通过上下电串口执行 `uut-switch<编号>.off/on`，异常时整组重试。
4. 等待设备重启完成，确认命令串口 shell/root 可通信。
5. 每次录音前执行并验证：
   ```sh
   stop iflytek_audio_middleware
   ```
6. 检查 `/data/sao40s.wav` 存在。
7. 下发播音命令：
   ```sh
   tinyplay /data/sao40s.wav &
   ```
8. 如果未看到 `Playing sample`，最多重试 10 次，每次间隔 3 秒。
9. 如果 10 次都失败，重启设备并保留当前录音名继续重试，不重新生成录音名。
10. 播音成功后立即下发录音命令。默认 16k：
    ```sh
    tinycap "<远端录音文件>.pcm" -d 0 -c 8 -r 16000 -b 16 -p 512 -T 50
    ```
11. 如果用户明确要求朝歌使用 48k，则录音命令改为：
    ```sh
    tinycap "<远端录音文件>.pcm" -d 0 -c 8 -r 48000 -b 16 -p 512 -T 50
    ```
12. 录音结束后执行 `sync`，等待 marker 返回，再复查文件大小和格式。

### 朝歌校验要点

- 默认有效格式：`16000 Hz / 8 通道 / 16-bit / 50 秒`。
- 16k 理论 50 秒 WAV 大小为 `12,800,044` 字节；如 tinycap 输出 `Captured <frames> frames`，优先按 `44 + frames * 8 * 2` 计算期望大小。
- 如果朝歌被明确指定为 48k，则按 `48000 Hz / 8 通道 / 16-bit / 50 秒` 校验；历史 48k 正常文件大小常见为 `38,404,140` 字节，仍应优先结合 captured frames 计算。

## 创维方案

### 默认串口与参数

- 默认日志串口：`COM10@921600`。
- 默认命令串口：`COM8@921600`，该口是设备 Linux shell，历史提示符为 `root@MKA05:/ #`。
- 默认上下电串口：`COM15@115200`。
- 默认 switch 编号：`4`，但每次任务开始时可被用户覆盖。
- 创维方案只能使用 `48000` 采样率；不能使用 `16000` 或其他采样率。

### 创维每轮流程

1. `COM10` 日志串口先启动，持续记录到任务结束。
2. 生成本轮录音路径，写入 `[RECORD_TAG]`。
3. `COM15` 执行 `uut-switch<编号>.off/on`，异常时整组重试。
4. 等待 `COM8` shell 恢复，确认命令可执行。
5. 每轮录音前执行：
   ```sh
   stop audioserver
   tinymix -D 0 0 110
   ```
6. 下发播音命令：
   ```sh
   tinyplay /data/sao40s.wav -D 0 -d 2 &
   ```
7. 下发录音命令：
   ```sh
   tinycap "<远端录音文件>.pcm" -D 0 -d 2 -c 8 -r 48000 -b 16 -T 50 &
   ```
8. 等待录音自动结束，执行 `sync`，再检查文件。

### 创维校验要点

- 固定有效格式：`48000 Hz / 8 通道 / 16-bit / 50 秒`。
- 历史稳定文件大小为 `38,404,140` 字节，对应 `Captured 2400256 frames`，时长约 `50.005333s`。
- 若 tinycap 输出 captured frames，优先按 `44 + frames * 8 * 2` 计算期望大小。
- 创维曾验证 `-D 0 -d 2 -r 16000` 会失败或只生成 44 字节头；不得把 16k 作为创维有效压测方案。

## 通用结果判定

每条录音至少检查：

- `tinyplay` 是否出现 `Playing sample`。
- `tinycap` 是否出现 `Capturing sample`。
- 是否出现 `Captured <frames> frames`。
- 录音文件是否存在。
- 文件格式是否符合当前方案采样率、8 通道、16-bit。
- 文件大小是否与 captured frames 或方案期望大小一致。
- `sync` 后再次检查文件大小是否稳定。

异常必须写入：

- `errRecord.txt`
- `summary.json`
- `summary.jsonl`
- `tool.log`
- 必要时同步到 `plan.md`

## 终端与本地输出要求

- 终端每次迭代都输出：`第 N/M 次开始` 和 `第 N/M 次结束 PASS/FAIL ...`。
- 每次输出要包含当前录音路径、文件大小、采样率、剩余空间检查结果（如本轮触发）、错误原因。
- 本地任务目录至少包含：
  - `<COM>_<设备>日志串口.log`
  - `<COM>_<设备>命令串口.log`
  - `<COM>_上下电控制串口.log`
  - `tool.log`
  - `terminal.log`
  - `summary.json`
  - `summary.jsonl`
  - 如有异常则包含 `errRecord.txt`
- `summary.json` 必须记录本轮设备名、方案名、实际串口映射、switch 编号、采样率、每条录音路径、分桶目录、大小、重试次数、空间检查和错误原因。

## 历史注意


- 早期朝歌流程曾直接写 `/mnt/media_rw/sda1/record`，后续默认已改为 `/data/record`；如果用户临时要求直接写 U 盘，必须每条录完 `sync`，否则下一轮上下电可能导致文件变小或截断。
- 早期工具名 `tools\xmosRecord\run_usb_record_stress.py` 中的 `usb` 指设备侧 U 盘/挂载路径，不是 Windows USB 声卡录音；后续脚本应优先按本 skill 的 `/data/record` 和设备方案规则更新。
- `task_20260428_180433_48k_d0d2_500_data_spacecheck` 是创维连续播录压测，不包含 `COM15` 上下电，不能作为上下电重启压测证据。
- 如果用户只要求连续播录，必须在任务名、summary 和终端输出中明确标记“未执行上下电”。

## 双设备独立压测（共享上下电队列）

当前双设备压测不再要求朝歌和创维同步完成同一轮。使用 `tools\xmosRecord\run_dual_independent_usb_record_stress.py`：

- `COM5 @ 115200` 只作为共享上下电控制串口，由队列串行执行上下电请求。
- 朝歌和创维各自独立循环：申请上下电、等待本设备启动、执行本设备播录音、校验文件；某一台失败不阻塞另一台继续压测。
- 队列只串行化上下电命令；设备启动等待和播录音阶段并行运行。
- 录音均写入各自设备的 `/data/record/<时间戳目录>`；单目录 100 条，满 100 条换新时间戳目录。
- 每台设备每 10 条检查一次 `/data/record` 剩余空间；只有明确解析到剩余空间且小于 1G 时，才停止该设备继续启动新一轮。若串口环境异常或 `df` 输出未解析到，只记录告警，不停止任务。

### 当前双设备参数

- 朝歌：
  - CSK 日志串口：`COM13 @ 921600`
  - 上位机串口：`COM14 @ 115200`
  - 上下电命令：`uut-switch4.off` / `uut-switch4.on`
  - 录音流程：`stop iflytek_audio_middleware`，`tinyplay /data/sao40s.wav &`，`tinycap <录音文件>.pcm -d 0 -c 8 -r 16000 -b 16 -p 512 -T 50`
  - 正常文件大小：`12,812,332` 字节
- 创维：
  - CSK 日志串口：`COM9 @ 921600`
  - 上位机串口：当前电脑识别为 `COM12 @ 921600`（如设备枚举为其它端口，按实际端口覆盖）
  - 上下电命令：`uut-switch3.off` / `uut-switch3.on`
  - 录音流程：`stop audioserver`，`tinymix -D 0 0 110`，先后台执行 `tinycap <录音文件>.pcm -D 0 -d 2 -c 8 -r 48000 -b 16 -T 30 &`，再执行 `tinyplay /data/sao40s.wav -D 0 -d 2 &`
  - 正常文件大小：`23,068,716` 字节

### 跑到指定时间

```powershell
python -X utf8 tools\xmosRecord\run_dual_independent_usb_record_stress.py --devices both --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_dual_independent_until_0830 --iterations 9999 --stop-at "2026-04-30 08:30" --min-start-seconds 180 --power-port COM5 --power-baud 115200 --chaoge-csk-port COM13 --chaoge-csk-baud 921600 --chaoge-host-port COM14 --chaoge-host-baud 115200 --chaoge-power-prefix uut-switch4 --chuangwei-csk-port COM9 --chuangwei-csk-baud 921600 --chuangwei-host-port COM12 --chuangwei-host-baud 921600 --chuangwei-power-prefix uut-switch3 --remote-record-root /data/record --records-per-dir 100 --disk-check-interval 10 --min-free-bytes 1073741824
```

## 输出要求

- 终端每次迭代都输出：`第 N/M 次开始` 和 `第 N/M 次结束 PASS/FAIL ...`；双设备独立脚本按设备分别输出，例如 `朝歌 第 N/M 次...`、`创维 第 N/M 次...`。
- 本地任务目录必须包含各设备 CSK 日志、上位机日志、共享上下电日志、`tool.log`、`summary.json`；如有异常则包含 `errRecord.txt`。
- `summary.json` 记录每条录音路径、分桶目录、大小、重试次数、错误原因、空间检查结果和停止原因。
- 双设备独立脚本额外写入共享上下电队列日志，便于追踪 `COM5` 上每次 `uut-switch*.off/on` 操作。

## 长虹四设备方案（共享上下电队列）

使用：`tools\xmosRecord\run_changhong_quad_record_check.py`。

- 四台设备各自独立使用自己的 CSK/上位机串口；只有上下电共用 `COM14 @ 115200`，由队列串行执行。
- 上下电命令使用正确拼写 `uut-switch*.off/on`。
- 不查询设备剩余空间；每次开机后录音前等待 `/mnt/media_rw/sda1` 在 `/proc/mounts` 中真实挂载，默认最多等待 120 秒，避免刚开机 U 盘未就绪时误写到假目录。
- 录音保存到各自设备的 `/mnt/media_rw/sda1/bsrecord/<时间戳目录>`，单目录最多 100 条。
- 录音流程：`stop iflytek_audio_middleware`，`tinyplay /data/sao40s.wav &`，`tinycap <录音文件>.pcm -d 0 -c 8 -r 16000 -b 16 -p 512 -T 50`。
- 正常文件大小按当前 16k/8ch/16bit/50s 环境校验为 `12,812,332` 字节。

### 当前长虹四设备参数

- 长虹1：CSK `COM4 @ 921600`，上位机 `COM5 @ 115200`，上下电 `uut-switch1.off/on`
- 长虹2：CSK `COM9 @ 921600`，上位机 `COM7 @ 115200`，上下电 `uut-switch2.off/on`
- 长虹3：CSK `COM6 @ 921600`，上位机 `COM3 @ 115200`，上下电 `uut-switch3.off/on`
- 长虹4：CSK `COM10 @ 921600`，上位机 `COM8 @ 115200`，上下电 `uut-switch4.off/on`

### 5 次链路验证

```powershell
python -X utf8 tools\xmosRecord\run_changhong_quad_record_check.py --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_changhong_quad_try5 --iterations 5
```

### 单设备复测

```powershell
python -X utf8 tools\xmosRecord\run_changhong_quad_record_check.py --devices changhong1 --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_changhong1_single_debug1 --iterations 1
python -X utf8 tools\xmosRecord\run_changhong_quad_record_check.py --devices changhong3 --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_changhong3_single_debug1 --iterations 1
```
