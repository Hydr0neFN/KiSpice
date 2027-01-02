# KiSpice

![賽車剪影甩尾進場，排氣管噴出火焰，點亮由銅箔走線拼成的 KiSpice 字樣](docs/images/kispice.gif)

[English](README.md) | 繁體中文

KiCad 專案用的虛擬工作台。現成的電路圖不用改就能上電模擬，點一下 net 就能看電壓和波形，電路圖和 PCB 上都可以量測。
需要 KiCad 9.0.1 以上的版本。KiSpice [裝好](#安裝)後，KiCad 工具列上會多一顆按鈕。

![KiSpice 裡的範例電路板：電路圖上標出電壓，電表顯示 V(/OUT) 的讀值，下方是波形](docs/images/probe.png)

KiCad 本來就有模擬器，但是每顆元件都要先指定模型，訊號源也要畫進電路圖。一般產品的電路圖，通常兩樣都沒有。
這種電路圖，KiSpice 可以直接讀。電源、訊號和探棒都放在工作台（bench）上，存在 KiSpice 自己的檔案裡。每顆元件會自動配上模型，配不到的就當成開路，並且標示出來。
模擬用的是 KiCad 內附的 ngspice，全部在你自己的電腦上跑。

想讓 AI 幫你畫電路圖、做 PCB layout，可以搭配同系列的 [KiChow](https://github.com/Hydr0neFN/KiChow)。

## 功能

- **量測。** 滑鼠移到 net、接腳或元件上，就看得到電壓、電流或功率，點一下就畫成波形。放上第二支探棒，可以量兩條 net 之間的電壓。
- **供電。** 在 net 上接電源供應器（可以設限流）、電池、訊號產生器或負載。電表和示波器探棒跟真的一樣，接上去就會影響電路。
  電路圖上的電池模型，兩端都接了線就會供電。如果又在它兩端接上電壓不同的電源供應器，KiSpice 會警告，但照樣模擬。
- **調整參數。** 拉動滑桿，結果馬上跟著變。可以做參數掃描、由目標值反推元件值、換成 E 系列的標準值，再寫回電路圖。
  一個變數可以同時連動好幾個值。用蒙地卡羅分析、靈敏度排序和最差情況分析，可以看出元件公差的影響有多大。
- **分析電路**（0.3 新增）。看訊號的頻譜、雜訊主要來自哪幾顆元件、迴路的增益裕度和相位裕度（不必把迴路斷開），還有每顆元件的功耗和整體效率。
- **使用 LTspice 的模型。** 直接搜尋你電腦上的 LTspice 元件庫，IC 也找得到。KiSpice 會把模型轉成 ngspice 看得懂的寫法，再對應到你電路圖上那顆元件的接腳。
- **使用原廠提供的模型檔。** SPICE 檔可以直接用，PSpice 和 HSPICE 的語法也支援。磁珠、電感、電容和濾波器可以用 [S 參數檔](docs/TOUCHSTONE.md)，數位 IC 可以用 [IBIS 檔](docs/IBIS.md)模擬接腳上的波形。
  SPICE 模型和 S 參數檔還可以拿來產生 KiCad 符號。
- **實體電路板除錯。** PCB 的銅箔上會標出應該量到的電壓。把三用電表量到的值填進去，KiSpice 就會列出可能的故障，並建議下一步該量哪裡。
- **看溫度**（0.3 新增）。依元件功率和 PCB 鋪銅估算每顆元件有多熱，並在板子上畫出溫度分布。很適合拿來[比較不同的 layout](docs/HEAT.md#how-good-it-is)，但算出來的溫度數值僅供參考。
- **看磁場**（0.4 新增）。先跑暫態模擬，再用算出來的電流畫出電路板附近的磁場分布。適合拿來[比較同一個電路的兩種 layout](docs/EMI.md)，但不能取代 EMC 測試。
- **檢查規格。** 量測值可以設上下限，在網頁上或 CI 裡檢查。元件的電壓、電流或功率太高時，KiSpice 會警告。

![Tune：C6 用七個值做 AC 掃描，右邊是滑桿](docs/images/tune.png)

![Debug：板子上有兩個讀值不對，判斷結果是 R3 開路](docs/images/debug.png)

## 版本

本頁介紹的是最新版 0.4.2。

| 版本 | 狀態 | 新增的功能 |
|---|---|---|
| 0.4 | [最新版](https://github.com/Hydr0neFN/KiSpice/releases/latest) | [看磁場](docs/EMI.md)：**EMI** 分頁和 `kispice emi`。0.4.1 起，安裝、更新和移除都[不用進 KiCad 視窗](#安裝) |
| 0.3 | 已併入 0.4 | [看溫度](docs/HEAT.md)、雜訊、迴路增益、頻譜、功耗和效率、LTspice 26.2 的元件庫、問題回報（`kispice report`） |
| 0.2 | [舊版](https://github.com/Hydr0neFN/KiSpice/releases/tag/v0.2.0) | [S 參數檔](docs/TOUCHSTONE.md)和 [IBIS 檔](docs/IBIS.md) |
| 0.1 | [舊版](https://github.com/Hydr0neFN/KiSpice/releases/tag/v0.1.0) | 量測、供電、調整參數、LTspice 模型、實體電路板除錯、檢查規格 |

在 Windows 上要打開別人的專案，請用 0.3 以上的版本。用 0.1 或 0.2 打開的話，Windows 可能會把你的帳號和密碼雜湊送到別台電腦（原因見[安全性](#安全性)）。
每一版改了什麼，都列在 [CHANGELOG](CHANGELOG.md)（英文）。

## 安裝

需要 KiCad 9.0.1 以上。LTspice 不一定要裝。如果是 Ubuntu 24.04 或 Debian 13，還要執行 `sudo apt install ngspice`，邏輯閘和一部分模型才跑得起來。

### 安裝到 KiCad 工具列

1. 先關掉 KiCad。
2. **Windows：**下載 [KiSpice-Setup.exe](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-Setup.exe)，點兩下就能安裝，不需要系統管理員權限。
   **macOS、Linux：**在終端機執行這一行：
   ```
   curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh
   ```
3. 打開 KiCad，再打開電路圖或 PCB，按鈕就在上方的工具列。第一次使用時，KiCad 需要連網建立執行環境，大約要一分鐘。

   安裝程式會自己找到 KiCad。電腦裡已經有 KiSpice 的話，就直接更新或修復，舊版留下的檔案也會一起清掉。按鈕要靠 KiCad API 才能用，所以安裝程式會順便幫你啟用它。你的專案和其他外掛都不會動到。
   安裝檔沒有花錢買程式碼簽章，Windows 可能會跳出「Windows 已保護您的電腦」，按**其他資訊**，再按**仍要執行**。
   在 Linux 版的 KiCad 10.0.9 上，打開另一個編輯器之後，按鈕有時候會不見，或是按了沒反應。遇到這種情況，把 KiCad 整個關掉重開，一開好就先開你要用的那個編輯器；也可以直接在終端機執行 `kispice open`。

![KiCad 10 的 PCB 編輯器裡的按鈕](docs/images/button.png)

按下去就會在瀏覽器打開 KiSpice。PCB 編輯器開著的時候，在 KiCad 選了哪顆元件，KiSpice 也會跟著選；反過來，在 KiSpice 也能選取 KiCad 裡的元件和 net。

### 在終端機使用

要寫腳本、跑 CI，或是習慣用終端機的話，可以這樣裝。要先裝 [uv](https://docs.astral.sh/uv/getting-started/installation/)（用來安裝 Python 工具的小程式）。

```
uv tool install https://github.com/Hydr0neFN/KiSpice/archive/refs/tags/v0.4.2.zip
kispice doctor                 # 檢查有沒有裝好
kispice open PROJECT           # PROJECT 可以是專案資料夾或 .kicad_pro 檔
```

終端機找不到 `kispice` 的話，執行 `uv tool update-shell`，再開一個新的終端機。習慣用 pipx 的話，用 `pipx install` 接同一個網址也可以。KiSpice 不用再裝別的 Python 套件。

### 更新

- **KiCad 工具列：**照安裝步驟再做一次，安裝程式會自己判斷你目前裝的是哪一版。工作台檔會留著。
- **終端機：**執行 `kispice update`，它會顯示最新的版號和更新指令。

### 移除

先關掉 KiCad，再選一種方式：

- **Windows：**設定 > 應用程式 > KiSpice > 解除安裝。
- **macOS、Linux：**`curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh -s -- uninstall`
- **在 KiSpice 頁面**（各系統都可以）：按右上角的 **?**，再按 **Remove KiSpice...**。
- **終端機版：**執行 `kispice uninstall`。Windows 使用者最後還要把畫面上顯示的那行指令跑一次。

按鈕、KiCad 幫它建的 Python 環境、快取、暫存檔，以及 KiCad 設定裡跟 KiSpice 有關的項目，都會一次清乾淨。
工作台檔（`*.kispice.json`）、模型和備份，預設都會保留。想一起刪的話，在頁面上打勾，或在 `kispice uninstall` 後面加 `--delete`（可以填 `bench`、`models`、`backups`）。電路圖還在用的模型不會刪，電路圖和其他外掛也不會動到。KiCad API 的開關會保持開啟，因為其他外掛可能也要用（**設定 > 偏好設定... > 外掛程式**）。

### 用擴展內容管理員安裝

也可以在**擴展內容管理員**（Plugin and Content Manager）按**從檔案安裝...**，選 [KiSpice-kicad.zip](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-kicad.zip)，再到**設定 > 偏好設定... > 外掛程式**勾選**啟用 KiCad API**。在那裡按**卸載**的話，Python 環境（約 50 MB）和 KiSpice 的快取會留在電腦裡，所以建議從 KiSpice 頁面移除。

## 快速上手

下載 [KiSpice-examples.zip](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-examples.zip) 並解壓縮。用 KiCad 打開 `sensor-board/sensor-board.kicad_pro`，再打開電路圖，按工具列上的 KiSpice 按鈕。用終端機的話，執行 `kispice open sensor-board`。

這個範例是一塊小的感測器板。工作台上已經接好 12 V 輸入，感測器接頭也餵了 100 Hz 的訊號。介面目前只有英文。

1. 按 **Run**，再點一條 net，就會畫出它的波形。
2. 按 **I** 鍵，滑鼠移到元件上就會顯示電流。按 **V** 鍵切回電壓。
3. 打開 **Tune**，開啟 **Live**，然後拉動 R4。放大器的增益會即時跟著變。
4. 打開 **Debug** 和 PCB，在 `AMP_OUT` 和 `OUT` 都填 0.2 V，再按 **Find the fault**。

另一個範例 `buck-converter` 是降壓轉換器，同一個電路做了兩種 layout，可以[比比看哪一種磁場比較小](docs/EMI.md#an-example)。

換成自己的專案，在 net 上按右鍵就能接電源。按 **?** 鍵會列出所有快速鍵。
用 KiCad 的時候，KiSpice 可以一直開著。電路圖、PCB 或模型檔只要有更新，KiSpice 幾秒內就會重新讀取，並把之前的結果標成過時。

## 模型

| 元件 | 模型 |
|---|---|
| R、C、L、跳線、開關 | 理想元件，數值照電路圖，電感另外串 1 mΩ 電阻。寫成 `10uF 16V` 或 `4k7 1%` 也看得懂 |
| 保險絲、磁珠 | 通用模型，畫面上會註明是典型值。保險絲當成 50 mΩ 的電阻；磁珠的直流電阻取典型值，100 MHz 阻抗照元件值標的數字，沒標就用 600 Ω |
| 二極體、LED、電晶體、運算放大器、比較器、線性穩壓器 | 通用模型，用典型值。常見型號的參數取自 [datasheet](docs/PART-DATA.md) |
| 電路圖裡已經填了模擬欄位的元件 | 照欄位指定的模型 |
| 你自己指定模型的元件（哪一種都可以） | LTspice 元件庫的模型、SPICE 檔、S 參數檔、IBIS 檔、自己寫的 SPICE 敘述，或當成定電流負載 |
| 其他 IC | 當成開路。KiSpice 會標示出來，不會自己編一個模型 |

`Amplifier_Operational` 元件庫的符號一律用運算放大器模型，就算說明寫的是 JFET input 也一樣。
使用內建模型的運算放大器和比較器，只要有電源接腳懸空，KiSpice 就會發出警告。如果電源接腳畫在另一個單元（unit）上，記得把那個單元也放進電路圖並接好線。
Checks 和 `kispice op` 會把設為不參與模擬的元件和 DNP 元件分開列出。

LTspice 26 的元件庫有 9,967 個模型，KiSpice 可以用其中 5,702 個。其餘的幾乎都是編譯過或加密的，例如 LT1013。這些模型只有 LTspice 自己能跑，KiSpice 也不會去解密。
在 Windows 版 LTspice 26.2 上，KiSpice 會直接讀取 `LTspiceLib.db`，並把你電腦上的 `lib` 內容展開到本機快取（不會上傳或公開）；有需要也可以把 `KISPICE_LTSPICE` 設成 `lib` 資料夾或 `LTspiceLib.db` 的路徑。
LTspice 的電路圖（`.asc`）也能跑：[先匯入 KiCad](docs/LTSPICE.md#an-ltspice-schematic)，KiSpice 會直接沿用原本的訊號源和分析設定。

## 結果準不準

- 結果準不準，要看模型準不準。KiSpice 會標出每個模型的來源。檢查規格時，只要用到通用模型，就不算通過：網頁會顯示「in range」，並註明「Not proved」；命令列則顯示「UNVERIFIED」。
- 同樣的電路用 LTspice 26 和 KiSpice 各跑一次：工作點 390 個裡有 387 個、暫態分析 101 個裡有 95 個，兩邊差距不到 2%。
  另外把 LTspice 內附的 198 張範例電路圖匯入 KiCad 比對工作點，KiSpice 有 176 張和 LTspice 一致，KiCad 的模擬器則是 18 張。不一致的都列在[比對結果](docs/LTSPICE.md#compared-with-ltspice)裡。
- 浮接的 net 沒有確定的電壓，KiSpice 就不顯示數字。ngspice 算出來的電壓如果有效位數不足，KiSpice 也會警告。這兩種狀況 ngspice 本身都不會提醒你。
- 溫度部分拿有實測數據的板子驗證過：判斷兩種 layout 哪一種溫度比較低，220 組全對。但要看溫度的絕對值就沒那麼準：53 筆溫升資料中，39 筆誤差在 25% 以內，最差的一筆高估了 67%。
  詳見[比對結果](docs/HEAT.md#how-good-it-is)。

## 限制

- 能做的分析有工作點、暫態、AC 和 DC 掃描、雜訊、迴路增益和頻譜。要跑 S 參數分析或自己的 ngspice 指令，請用 KiCad 的模擬器。
- 切換式穩壓器和微控制器沒有通用模型。可以在穩壓器的輸出端接一組電源代替，或自己指定模型。
  微控制器有 IBIS 檔的話，可以模擬接腳上的波形，但不會執行韌體。
- 模擬電路時，銅箔當作理想導體，不考慮走線電阻、串音和電磁效應。
- 每個專案都要有一條接地的 net。

## 安全性

SPICE 檔裡可能夾帶指令，讓 ngspice 執行你電腦上的程式。KiSpice 會先檢查每一行，認不得的就擋下來，不會交給 ngspice，所以別人的專案也可以放心打開。
網頁只開放本機使用：伺服器只監聽 127.0.0.1，而且要有 token 才連得上。KiSpice 不會把任何東西傳到網路上。
專案裡也可能引用別台電腦上的檔案，例如 `//server/share/model.lib`。程式一打開這種路徑，Windows 就可能把你的帳號和密碼雜湊送到那台電腦。所以在 Windows 上，KiSpice 不會開這種檔案。專案裡有這種路徑、有 KiSpice 解不出來的檔名，或電路圖、符號庫表、專案檔的寫法跟 KiCad 存出來的格式不一樣，KiSpice 就不會啟動 kicad-cli，而且會告訴你是哪個檔名或檔案有問題。如果專案本來就放在檔案伺服器或網路磁碟機上，同一台伺服器上的檔案可以照常使用。如果你信任這個專案，而且需要用到別台伺服器上的檔案，把環境變數 `KISPICE_NETWORK_FILES` 設成 `1` 就能放行。設定之後，KiSpice 對所有專案都不再做這項檢查。

## 命令列

`PROJECT` 可以是專案資料夾，也可以是 `.kicad_pro`、`.kicad_sch` 或 `.kicad_pcb` 檔。沒寫的話就用目前的資料夾。

```
kispice check PROJECT                                    # 檢查工作台上設的上下限。CI 可以直接看 exit code，加 --junit FILE 會輸出報告
kispice op PROJECT                                       # 印出工作點
kispice run PROJECT --ac 10 10k --measure "bw(V(/OUT))"
kispice run PROJECT --set R4=47k --measure "pp(V(/OUT))"
kispice spectrum PROJECT "V(/OUT)" --tran 50m            # 列出訊號頻譜的峰值（加上 --csv FILE 可把整個頻譜存成檔案）
kispice noise PROJECT OUT --source SIG1 --band 10 100k   # 算出某條 net 上的雜訊，並列出貢獻最多雜訊的元件
kispice loop PROJECT U2.1 --band 10 10M                  # 迴路增益、相位裕度和增益裕度
kispice power PROJECT                                    # 每顆元件的功耗和整體效率
kispice heat PROJECT --power U1=0.8 --png heat.png       # 算出元件溫度，並畫出板子的溫度分布（--no-traces、--pad PSU1+=J1.1）
kispice heat PROJECT --air 2 --sink U1=10 --box 0.06     # 模擬吹風扇、裝 10 K/W 散熱片、放進密閉機殼（--plate 25：接冷板）
kispice heat PROJECT --shares --html report.html         # 列出熱是哪些元件造成的，並把報告存成一個檔案
kispice heat-reach PROJECT                               # 環境溫度最高可以到幾度（--what LOAD1.ohms：指定的數值最多可以調到多少）
kispice heat-compare PROJECT --rev HEAD~1                # 改板前後的溫度差多少（--with OTHER.kicad_pro、--png FILE）
kispice emi PROJECT --tran 20u --with old.kicad_pcb      # 電路板附近的磁場，改 layout 前後差多少（--png FILE、--csv FILE）
kispice parts PROJECT                                    # 列出每顆元件和它用的模型
kispice deck PROJECT                                     # 印出交給 ngspice 的電路
kispice search ADP7102                                   # 搜尋 LTspice 元件庫
kispice import model.lib PROJECT                         # 用模型產生 KiCad 符號
kispice import bead.s2p PROJECT --ref FB                 # 用 S 參數檔產生磁珠的符號
```

## 回報問題

按網頁右上角的 **?**，選 **Report a problem**，或執行 `kispice report path/to/project`，就會打包出一個 zip 回報檔。
打包時，KiSpice 會先清掉家目錄和專案資料夾的路徑、使用者名稱、電腦名稱和 token，也不會自動上傳任何資料。把回報檔附到 issue 之前，請先打開檢查一遍。

## 文件（英文）

- [LTspice 和其他 SPICE 檔](docs/LTSPICE.md)：哪些能用、怎麼匯入電路圖、跟 LTspice 比對的結果
- [S 參數檔](docs/TOUCHSTONE.md)和 [IBIS 檔](docs/IBIS.md)：怎麼用、模型準不準、有哪些限制
- [溫度](docs/HEAT.md)：怎麼用、怎麼算、和實測電路板的比對結果
- [磁場](docs/EMI.md)：怎麼用、怎麼算、哪些事不能靠這張圖判斷
- [CHANGELOG](CHANGELOG.md)：每一版改了什麼
- [KiSpice 怎麼運作](docs/ARCHITECTURE.md)：有哪些模組、一次模擬從頭到尾的流程、測試
- [HTTP API](docs/API.md)、[網頁介面](docs/PAGE.md)、[元件資料的來源](docs/PART-DATA.md)

## 授權

[Apache-2.0](LICENSE)，附 [NOTICE](NOTICE)。字型 Barlow Semi Condensed 採用 [SIL Open Font License](kispice/web/fonts/OFL.txt)。KiSpice 裡沒有任何 LTspice 或元件廠商的模型。
