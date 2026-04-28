# bootship

用于 D:\revolution4s\obu\bootship 项目的设备侧命令录音压测：通过 COM15 控制 uut-switch4.off/on 上下电，通过 COM14@921600 持续保存 CSK 算法日志并写入 RECORD_TAG，通过 COM13@115200 进入 root 后执行 stop iflytek_audio_middleware、tinyplay /data/sao40s.wav & 和 tinycap 8 通道 48k/16bit/50s 录音到 /mnt/media_rw/sda1/record。用于执行 5/100/500/1000 次循环验证、每 100 条录音切换时间戳目录、tinyplay 未出现 Playing sample 时重试并在失败后保留录音名重启重试、校验 PCM 文件大小与记录异常。

## Skill layout

- `SKILL.md`
- `tools/xmosRecord/run_power_cycle_record_once.py`
- `tools/xmosRecord/run_power_cycle_tinycap_loop.py`
- `tools/xmosRecord/run_power_cycle_tinycap_once.py`
- `tools/xmosRecord/run_usb_record_stress.py`

## Install the skill

Copy this folder into:

```text
~/.codex/skills/bootship
```

Then restart Codex.

## Usage and workflow

## 固定约束

- 每次开始工作先读取并维护当前目录 `plan.md`；没有就创建。
- 本 skill 文件必须保持中文为主，保存为 UTF-8，避免乱码。
- 当前项目根目录：`D:\revolution4s\obu\bootship`。
- 当前压测使用设备侧命令录音，不使用 Windows USB 声卡、ASIO 或 XMOS 本地录音。
- 日志必须按任务保存到本地 `record\<task_name>`；串口日志分开保存，工具日志单独保存。

## 串口定义

- `COM14 @ 921600`：CSK 算法日志串口，任务期间持续连接保存日志。
- `COM13 @ 115200`：上位机命令串口，负责登录/进入 root、清理音频服务、下发播放和录音命令。
- `COM15 @ 115200`：上下电控制串口，负责发送 `uut-switch4.off` 和 `uut-switch4.on`。

## 设备侧录音规则

- 设备侧录音根目录：`/mnt/media_rw/sda1/record`。
- 每个任务在根目录下创建时间戳目录，例如 `/mnt/media_rw/sda1/record/20260427202327`。
- 单个目录最多保存 100 条 PCM；超过 100 条时，新建下一个时间戳目录继续保存。
- 录音文件名使用当前时间戳精确到秒，例如 `20260427202329.pcm`。
- 每次迭代先生成录音名，并把完整远端路径写入 `COM14_CSK算法日志.log`，格式包含 `[RECORD_TAG]`，便于录音和 CSK 日志对应。

## 每次迭代流程

1. 确认 `COM14`、`COM13`、`COM15` 可打开；`COM14` 和 `COM13` 保持持续日志连接。
2. 通过 `COM15` 执行下电/上电：
   - `uut-switch4.off`
   - 等待约 2 秒
   - `uut-switch4.on`
   - 任一命令异常时，`off + on` 作为一组整体重试。
3. 观察 `COM14` 和 `COM13` 日志，确认设备重启完成，并等待稳定时间。
4. 通过 `COM13` 验证 shell 可通信，必要时执行 `su 0` 进入 root。
5. 每次录音前执行并验证：`stop iflytek_audio_middleware`，避免声卡被其他服务占用。
6. 检查 `/data/sao40s.wav` 存在。
7. 创建当前远端录音目录，切换到该目录。
8. 下发播音命令：`tinyplay /data/sao40s.wav &`。
9. 如果没有看到 `Playing sample:`，最多重试 10 次，每次间隔 3 秒。
10. 如果 10 次都失败，重启设备并保留本次录音名重新开始，不新建录音名。
11. 播音成功后立即下发命令录音：
    ```sh
    tinycap <录音文件名>.pcm -d 0 -c 8 -r 48000 -b 16 -p 512 -T 50
    ```
12. 下发录音命令 55 秒后检查文件。
13. 录音完成后执行 `sync`，等待 marker 返回，再复查文件大小，确认 U 盘数据落盘后才能进入下一轮上下电。

## 校验标准

- PCM 参数：`48000 Hz / 8 通道 / 16-bit / 50 秒`。
- 当前环境下正常文件大小固定为 `38,404,140` 字节。
- 每条录音检查：文件存在、大小等于 `38,404,140`、`tinyplay` 出现 `Playing sample:`、`tinycap` 出现 `Capturing sample:`、`sync` 后大小仍一致。
- 异常写入本地任务目录的 `errRecord.txt`，并同步写入 `summary.json` 和 `tool.log`。

## 推荐脚本

使用：`tools\xmosRecord\run_usb_record_stress.py`。

说明：这里的 `usb` 指设备侧 U 盘/挂载路径 `/mnt/media_rw/sda1/record`，不是 Windows USB 声卡录音。该脚本通过 `COM13` 下发 `tinyplay` 和 `tinycap` 命令完成录音。

### 5 次调试

```powershell
python -X utf8 tools\xmosRecord\run_usb_record_stress.py --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_usb_record_stress_try5 --iterations 5 --csk-port COM14 --csk-baud 921600 --host-port COM13 --host-baud 115200 --power-port COM15 --power-baud 115200 --remote-record-root /mnt/media_rw/sda1/record --records-per-dir 100
```

### 500 次压测

```powershell
python -X utf8 tools\xmosRecord\run_usb_record_stress.py --task-name task_$(Get-Date -Format yyyyMMdd_HHmmss)_usb_record_stress_500 --iterations 500 --csk-port COM14 --csk-baud 921600 --host-port COM13 --host-baud 115200 --power-port COM15 --power-baud 115200 --remote-record-root /mnt/media_rw/sda1/record --records-per-dir 100
```

## 输出要求

- 终端每次迭代都输出：`第 N/M 次开始` 和 `第 N/M 次结束 PASS/FAIL ...`。
- 本地任务目录必须包含：
  - `COM14_CSK算法日志.log`
  - `COM13_上位机播音串口.log`
  - `COM15_上下电控制串口.log`
  - `tool.log`
  - `summary.json`
  - 如有异常则包含 `errRecord.txt`
- `summary.json` 记录每条录音路径、分桶目录、大小、重试次数和错误原因。
- 500 次任务按每目录 100 条，应在设备侧产生 5 个时间戳录音目录。

## 历史注意

- 旧流程曾使用 Windows 侧 USB 声卡/ASIO 录音和模板分析；当前命令录音压测不要走该流程。
- 直接写 `/mnt/media_rw/sda1/record` 后必须 `sync`，否则下一轮上下电可能导致 PCM 文件变小或截断。
