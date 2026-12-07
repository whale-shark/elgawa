# elgawa — 構成・仕様書

対象読者: 本プロジェクト（`elgawa` / Python パッケージ `elgawa`）の利用者・開発者

---

## 1. 背景と設計目標

`elgawa` は、ホーム LAN 上の ECHONET Lite 対応機器を **独立プロセス + MQTT（Home Assistant MQTT Discovery）** によって Home Assistant と連携させるブリッジアプリケーションである。

設計上の基本方針:

1. **外部依存ゼロ（Pure Python 3.11+）**: `asyncio`・`sqlite3`・`tomllib`・`urllib`・`http.server` 等の標準ライブラリのみで完結し、コンテナ化や長期保守における依存破損リスクを排除する。
2. **デプロイ形態の透過性**: スタンドアロン実行・Docker コンテナ・Home Assistant OS（HAOS）アドオン（`ha-addons/elgawa/`）のいずれでも同一のアプリケーションコードで動作する。
3. **仕様データ駆動 + 例外吸収の二層構造**: ECHONET コンソーシアム公式の Machine Readable Appendix（MRA）を主データ源として全機器クラスを機械的に扱い、機種固有の通信特性や非公開領域は設定（`quirks` / `vendor_fields`）で宣言的に吸収する。
4. **捏造禁止と書き込み安全性**: 公式仕様や機器自身のプロパティマップに根拠のない選択肢・意味付けを生成しない。書き込み（`SetC`）は既定拒否（default-deny）・レート制限・ユニキャスト優先・即時 read-back・SQLite 監査ログを必須とする。

### 要求定義（R1〜R10）

| ID | 要求 |
|---|---|
| R1 | 機器の自動検出（マルチキャスト／ユニキャスト探索・受動通知観測）と状態把握 |
| R2 | Home Assistant へのエンティティ自動登録（MQTT Discovery）と再起動時の即時復元 |
| R3 | 読取（センサー）は全クラス対応、書込（制御）は許可ポリシーと機器マップに基づく制御下で対応 |
| R4 | 機器からの自発通知（INF）を優先し、通知非保証プロパティはポーリングで補完 |
| R5 | Home Assistant Core 側のカスタムコード追加なし（公式 MQTT インテグレーションのみ）で完結 |
| R6 | 単体実行・Docker コンテナ・HAOS アドオンで同一コードベースを共有 |
| R7 | 公式 MRA データセットを中心に据え、機種固有挙動は設定（`quirks`）で分離 |
| R8 | 起動時だけでなく稼働中の新規参加・離脱・オフライン遷移を継続的に反映 |
| R9 | マルチ EPC 一括取得と送信間隔ガードにより、家電ファームウェアへの通信負荷を最小化 |
| R10 | Zigbee2MQTT と同様に、電源投入・LAN 接続のみで Home Assistant のデバイス画面に自動出現する体験 |

---

## 2. 決定事項サマリ（ADR）

| # | 決定 | 理由・トレードオフ |
|---|---|---|
| D1 | **独立ブリッジ + MQTT Discovery** 方式を採用 | Home Assistant とプロセス分離され障害範囲が狭い。ログ追跡や単体検証が容易で、Node-RED 等の他コンシューマとも共存できる |
| D2 | ECHONET Lite プロトコル層および MQTT 3.1.1 クライアントを **Python 標準ライブラリで内製** | PyPI 上に汎用 ECHONET Lite ライブラリが存在せず、外部依存ゼロを維持することでアドオン・コンテナ配布を単純化できる |
| D3 | 仕様データの主データ源に **公式 Machine Readable Appendix（MRA JSON）** と **公式メーカーコード一覧（`list_code.xlsx`）** を採用 | 全クラスを手書き実装せずデータ駆動で展開可能。第三者著作物のためリポジトリおよびコンテナイメージには同梱せず、取得スクリプトまたは起動時自動取得で配置する |
| D4 | **書込は既定 `deny` の許可リスト制** + **機器自身の Set マップ権威** | ECHONET Lite にはプロトコル上の認証がないため、ブリッジ側でクラス／EPC の許可ゲートを設ける |
| D5 | 機器識別子は **`IPv4 アドレス + EOJ（クラス + インスタンス）`** から決定論的に導出（`elgawa-<ip>_<eoj>`） | ECHONET Lite フレームは MAC アドレスを運ばず、応答元 UDP ポートも機器により一時ポートとなるため `ip + EOJ` を恒久識別子とする（DHCP 固定割当を推奨） |
| D6 | 通信は **ECHONET Lite v2（Format 1、UDP `:3610`、IPv4 マルチキャスト `224.0.23.0`）** | 現行の住宅設備・家電で標準的に使われるフレーム形式。コンテナ実行時は `host` ネットワーク（または同一 L2 の `macvlan`）を使用する |
| D7 | レジストリと監査ログを **SQLite（WAL モード）に永続化**し、起動時に retained メッセージで即時再公開 | ブリッジや Home Assistant の再起動時に再インタビューを待たず UI 状態を復元（warm start）する |
| D8 | HAOS アドオン（`ha-addons/elgawa/`）は `addon-config` CLI で `/data/options.json` から `/data/config.toml` を生成 | スタンドアロン運用の `config.toml` をそのまま貼り付けて移行でき、設定スキーマの二重管理を防ぐ |
| D9 | 能動スキャン（定期・手動）+ ユニキャストシード + 受動フレーム観測の **3 チャネル発見** | マルチキャスト非応答の Wi-Fi アダプタや稼働中の機器追加を取りこぼさない |
| D10 | ポーリングは **通知有無に応じた 2 層周期 + プローブ読取** とし、厳密な二分探索縮退はインタビュー／手動更新に限定 | 一部無応答の機器が存在してもポーリング周期全体が遅延しない定常運用を保証する |

---

## 3. 先行実装サーベイ

### 3.1 ECHONET Lite ライブラリ・ツール

| 実装 | 形態 | 状態 | 備考 |
|---|---|---|---|
| `echonet-lite.js` (Sugimura) | Node.js ライブラリ | 活発 | 全クラス対応クライアントの参考実装 |
| `node-echonet-lite` (futomi/KAIT) | Node.js ライブラリ | 保守 | Format 1 フレーム（`EHD1=0x10`/`EHD2=0x81`、UDP `:3610`、`224.0.23.0`、`0xD6`、`0x9D/0x9E/0x9F`）の参照実装 |
| `nogu3/enl` | Rust CLI | 稼働 | ECHONET Lite CLI ツールの先行例（MIT） |
| KAIT `mraviewer2` | Web ビューア | 公式系 | 公式 MRA データ構造の参照ビューア |

### 3.2 Home Assistant 連携の既存実装

| 実装 | 形態 | 特徴・設計上の比較 |
|---|---|---|
| `scottyphillips/echonetlite_homeassistant` | HA Custom Component（HACS） | 成熟した統合（MIT）。HA プロセス内で動作し主要クラスを幅広くサポートする。本プロジェクトは独立ブリッジ＋MQTT 方式を採るため別アーキテクチャだが、クラス構造等の参考になる |
| `takecccc/homeassistant-echonetlite-jp` | HA Custom Component（HACS） | 日本語環境向けの HACS 統合（Apache-2.0） |
| `hassio-echonetlite2mqtt` (banban525) | HAOS アドオン（MQTT） | アドオン配布構成（`repository.yaml` + `config.yaml`）の先行事例。独自 API トピック中心の設計であり、本プロジェクトでは Home Assistant MQTT Discovery の自動構成・マルチ EPC 一括取得・継続スキャンを採用して差別化している |
| `kanwhoa/echonet2ha` | 独立アプリ（Rust） | 独立プロセス＋MQTT ブリッジの別言語実装例 |

### 3.3 方式比較

| 案 | 説明 | 強み | 弱み |
|---|---|---|---|
| A. 既存 Custom Component | HACS 等で HA 内に導入 | 導入が手軽で主要家電の UI が整っている | 独立プロセス構成にならず、未対応クラスや独自拡張はコンポーネント側の改修に依存する |
| B. **独立ブリッジ + MQTT（採用）** | 本プロジェクト | 全クラスを MRA データ駆動で展開でき、HA 非依存の単体テスト・内蔵 Web UI・HAOS アドオン移行が容易 | MQTT ブローカーが必要。MQTT Discovery の表現範囲に合わせた設計が必要 |

---

## 4. 全体アーキテクチャ

```mermaid
flowchart LR
    subgraph LAN["ホーム LAN（同一 L2 サブネット）"]
        subgraph AP["ECHONET Lite 機器"]
            AC["家庭用エアコン 0x0130"]
            APU["空気清浄機 0x0135"]
            WH["給湯・床暖房 0x0272/0x027B/0x02A6"]
            EM["太陽光・蓄電池・メータ 0x0279/0x027D/0x0280 等"]
            OT["その他仕様クラス"]
        end

        subgraph BR["elgawa（Python asyncio / 外部依存ゼロ）"]
            EP["UDP Endpoint (:3610 / 224.0.23.0)"]
            CORE["Protocol Core (codec / ESV)"]
            DISC["Discovery & Interview Client"]
            REG["SQLite Registry & Audit (WAL)"]
            SPEC["Spec Loader (MRA / MFR / EDT)"]
            MAP["Entity & Card Mapper"]
            HA["HA Discovery Payloads"]
            MQTT["Built-in MQTT 3.1.1 Client"]
            WEB["Built-in Web Console (REST + SSE)"]
            APP["BridgeApp / CLI"]
            EP --- CORE --- DISC --- REG
            SPEC --> DISC
            SPEC --> MAP
            REG --> MAP --> HA --> MQTT
            APP --- DISC
            APP --- MQTT
            APP --- WEB
        end

        subgraph HAIN["Home Assistant 環境"]
            MOSQ["MQTT ブローカー (Mosquitto 等)"]
            MI["公式 MQTT Integration"]
            UI["ダッシュボード / Energy / 自動化"]
        end
    end

    AC & APU & WH & EM & OT <-->|"ECHONET Lite UDP :3610"| EP
    MQTT <-->|"MQTT QoS 0/1 + Discovery"| MOSQ
    MI --- MOSQ --- UI
```

### モジュール責務（`src/elgawa/`）

| パッケージ | 主なファイル | 責務 |
|---|---|---|
| `core` | `message.py`, `esv.py` | Format 1 フレームの encode/decode、ESV 定数（`SetGet_SNA=0x5E` 等）、プロパティマップ復号（新旧 2 形式＋切り詰め耐性） |
| `net` | `endpoint.py`, `discovery.py` | UDP `:3610` ソケット（マルチキャスト `224.0.23.0` 参加）、探索・インタビュー、送信元ポート `:3610` 互換制御、ユニキャスト→マルチキャスト自動フォールバック、ベンダー範囲プローブ |
| `model` | `device.py` | `Eoj`・ノード・機器表現 |
| `store` | `registry.py` | SQLite WAL レジストリ（`nodes`, `devices`, `audit` テーブル、スキーマ自動マイグレーション、スレッドセーフ操作） |
| `spec` | `mra.py`, `mra_update.py`, `mfr.py`, `edt.py`, `names.py` | 公式 MRA JSON ローダ、公式配布ページの版数確認・自動取得、`list_code.xlsx` の標準ライブラリ解析（ふりがなルビ除去）、EDT スケーリング・日付／数値変換 |
| `mapping` | `entities.py` | EPC → `EntitySpec`（`sensor`/`switch`/`select`/`number`/`text`）、`ClimateSpec`（エアコン）、`FanSpec`（空気清浄機）、`vendor_fields` 派生センサー導出 |
| `ha` | `payloads.py` | Home Assistant MQTT Discovery トピック・JSON ペイロード組み立て（ブリッジデバイス、`via_device`、手動更新 button、MRA `update` エンティティ） |
| `mqtt` | `codec.py`, `client.py` | 内蔵 MQTT 3.1.1 パケット codec と非同期クライアント（QoS 0/1、LWT、再接続、トピック購読） |
| `web` | `server.py`, `logsink.py`, `index.html` | 内蔵 Web コンソール（`ThreadingHTTPServer` と `run_coroutine_threadsafe` によるイベントループ橋渡し、リングバッファ SSE ログ配信、単一ファイル vanilla JS UI） |
| `app` | `bridge.py` | 常駐オーケストレータ（warm start、定期／手動スキャン、2 層プローブ poll、INF 受信、`SetC` レート制限ゲート・read-back・監査） |
| `cli` | `main.py`, `addon.py` | CLI（`serve`, `scan`, `watch`, `get`, `set`, `audit`）および HAOS アドオン用設定変換（`addon-config`） |
| `sim` | `simulator.py` | ループバック検証・単体テスト用 ECHONET Lite ノードシミュレータ |

---

## 5. ECHONET Lite プロトコル層とポーリング設計

### 5.1 フレーム形式とトランスポート規約（ECHONET Lite Ver.1.14 準拠）

```text
EHD1=0x10 | EHD2=0x81 | TID(2B) | SEOJ(3B) | DEOJ(3B) | ESV(1B) | OPC(1B)
  + [EPC(1B) | PDC(1B) | EDT(PDC bytes)] × OPC
```

実装上の重要なプロトコル規則:

1. **UDP ポート `:3610` の厳守（宛先および送信元）**:
   - ECHONET Lite 仕様（Part II §1.1 / §5）は、ノードが UDP `:3610` でユニキャスト・マルチキャストを待ち受けることを定める。
   - 実機には「応答フレーム自体はエフェメラルポートから返すが、要求フレームは宛先 `:3610` でしか受け付けない」機器と、「**要求フレームの送信元ポートも `:3610` でなければ無視する**」機器が存在する。
   - そのため常駐ブリッジは `:3610` をバインドして送受信し、ユニキャスト要求が記録ポートで無応答の場合は自動的に宛先 `:3610` へフォールバックして経路を学習する。単発プローブツール（`tools/epc_probe.py`）も `:3610` バインドに対応する。
2. **`Get_SNA (0x52)` の EPC 単位採集**:
   - 一括 `Get` に対する `Get_SNA` 応答では、受理された EPC は同一フレーム内で `PDC > 0` と EDT を伴って返り、未対応 EPC のみ `PDC = 0` となる（OPC が減じた場合は末尾未処理）。バッチ全体を破棄せず受理分を即時回収し、未処理末尾のみ再試行することで送信フレーム数を削減する。
3. **プロパティマップ（`0x9D`/`0x9E`/`0x9F`）の二重形式と破損耐性**:
   - 16 個未満の直列形式と 16 個以上のビットマップ形式の双方を自動判別する。宣言個数より実データ長が短い切り詰め応答や、`b7=1` 条件を満たさない不正マップに対してもクラッシュせず有効部分のみを採用し、マップ非実装／破損ノードでは公式 MRA のクラス候補 EPC リスト（＋共通 `superClass`）へ自動フォールバックする。
4. **マルチキャスト・フォールバックと送信元 IP 帰属**:
   - 一部のゲートウェイ機器はユニキャストを無視しマルチキャストグループ（`224.0.23.0:3610`）宛の要求のみ処理する。ユニキャスト無応答時はマルチキャスト要求へ自動切り替えし、同一 EOJ を持つ複数機器が同時応答しても**送信元 IP アドレスで厳密に帰属**させる。
   - また、機器の起動ウィンドウによって一時的にマルチキャスト分類となった機器も、起床検知（offline → online 遷移）や起動時再検査（`transport` 未固定時）でユニキャスト応答が確認できればユニキャストへ自動昇格する。
5. **コントローラ EOJ（`0x05FFxx`）の除外**:
   - 同一 LAN 上の他コントローラが `0xD6` 探索に応答した場合も、制御対象機器ではないためインタビュー対象から除外する。

### 5.2 継続的発見と初期セットアップ

1. **能動マルチキャスト探索**: 起動時・定期（`scan_interval_s` 既定 900 秒）・手動要求時に `224.0.23.0:3610` へ `Get 0xD6`（自ノードインスタンスリスト S）を送信する。
2. **ユニキャスト探索シード（`scan_seed_ips`）**: マルチキャストに応答せずユニキャスト探索にのみ応答する機器向けに、指定 IP の `:3610` へ直接 `Get 0xD6` を送る。
3. **受動観測**: `:3610` を常時監視し、機器の電源投入時等に送出される起動通知（`0xD5` INF）や自発フレームから新規ノードを検出する。
4. **初回インタビューと拡張プローブ**:
   - 初回登録時に属性マップ（`0x9D`/`0x9E`/`0x9F`）とサポート EPC の現在値を取得し SQLite に保存する。
   - `spec_topup = true` 時は、不完全な Get マップしか返さない機器に対して MRA 定義 EPC を初回のみ追加確認する。
   - `vendor_probe = true`（既定有効）時は、未走査の機器に対して起動後 1 回だけベンダー独自範囲 `0xF0–0xFE`（15 EPC）を一括確認し、応答有無を SQLite `vendor_probe` 列（`done` / `tried`）に記録して以後の無駄な再走査を行わない。

### 5.3 変更観測 3 層とプローブ・ポーリング

ECHONET Lite にはブローカー型の購読機構がないため、MRA の `accessRule.inf` に基づく 3 層で状態変化を観測する。

| 層 | 対象 EPC | 動作・既定周期 |
|---|---|---|
| 1. 自発通知（INF `0x73` / INF_C `0x74`） | `inf: required` 等、機器が通知するプロパティ | 受信即時に値を更新し MQTT へ再公開 |
| 2. Fast tier ポーリング | `inf: optional` / `notApplicable`（通知非保証の設定温度・検知・積算値等） | `poll_fast_s`（既定 120 秒）。`poll_fast_by_ip` で IP ごとに周期変更または `0`（無効化）可能 |
| 3. Slow tier（安全網）ポーリング | `inf: required` およびベンダー独自 EPC | `poll_interval_s`（既定 300 秒）。静的記述子（`0x82`/`0x83`/`0x8A`/`0x8C`/`0x8D`/`0x8E`・マップ類）は再ポーリングしない |

**負荷保護とタイムアウト耐性**:
- **契機即時再読（kick）**: INF 受信時や `SetC` 成功後に相関プロパティを再読取する（fast 免除機器でも 60 秒フロアを守って全読取を実行）。
- **最小送信間隔ガード**: 同一機器への自動／手動 Get は最低 60 秒間隔（`KICK_MIN_GAP_S`）、パケット送出全体は `min_send_gap_s`（既定 0.3 秒）で直列化し、連続ポーリングに弱い家電ファームウェアを保護する。
- **定常ポーリングのプローブ化**: 定期ポーリング（fast / slow / kick）では無応答バッチの二分探索リトライを行わず 1 チャンク試行で即中断する（厳密な二分探索は初回インタビュー・手動「状態更新」ボタン・ベンダー初期走査のみで使用）。これにより休眠中の機器が存在してもポーリング周期全体が遅延しない。

---

## 6. レジストリ層（SQLite 永続化）

`store/registry.py` は標準ライブラリ `sqlite3`（WAL モード）で以下の情報を単一ファイル（既定 `var/registry.sqlite3`）に保持する。

- **`nodes` テーブル**: `ip`, `port`, `eojs`, `transport`, `last_seen`
- **`devices` テーブル**: `ip`, `eoj`, `transport`, `maps`（`0x9D`/`0x9E`/`0x9F`）、`readable`, `values`（最新 EDT バイト列）、`errors`, `vendor_probe`（`NULL` / `"done"` / `"tried"`）、`last_seen`
- **`audit` テーブル**: `ts`, `source`（`mqtt` / `climate` / `fan` / `web` / `cli`）、`ip`, `eoj`, `epc`, `value_hex`, `result`（`ok` / `queued` / `coalesced` / `unicast-unconfirmed` / `multicast-ambiguous` / `bad-payload` 等）

スキーマ追加時は `PRAGMA table_info` による自動 `ALTER TABLE` マイグレーションを行い、既存 DB を維持したままアップグレードできる。

---

## 7. マッピング層（MRA データ駆動 + 複合カード + 拡張機構）

### 7.1 単一 EPC エンティティ導出規則（`mapping/entities.py`）

各機器の `supported`（読取確認済み EPC）および Set マップ掲載 EPC に対し、以下の優先順で Home Assistant エンティティを生成する。書き込み系エンティティへの昇格は **`write_policy` 許可 ∩ 機器自身の Set マップ掲載**（マップ非回答機器のみ公式 MRA `accessRule.set`）を満たす場合に限る。

| 条件 | HA ドメイン | 仕様・安全制約 |
|---|---|---|
| 2 値 ON/OFF enum（`0x30/0x31`, `0x41/0x42` 等）で書込可 | `switch` | 公式ラベル `ON` / `OFF` で往復 |
| 1 バイト enum / level 範囲で書込可（単一選択肢アクション含む） | `select` | 選択肢は MRA 公式日本語ラベル＋`レベルN` のみ（`readOnly` や `other/undefined` は除外）。待機状態ラベルが存在しない単一アクション（積算リセット・ブザー等）の現在値は捏造せず `unknown` とする |
| 数値定義（`number_*`）で書込可 | `number` | `min` / `max` / `step` / `unit` を MRA から直接導出。範囲外・刻み外の入力はフレーム送信前に拒否し、機器が範囲外の特殊値（測定不可 `0x7E` 等）を返した現在値もクランプせず `unknown` とする |
| 構造体（`object` / 時刻等）または MRA 外ベンダー EPC で書込可（49B 以下） | `text` | `"0x..."` 形式の exact-hex 文字列で state と command を完全一致させ、バイト長を `min`/`max`/`pattern` で固定する。ベンダー EPC のデータ幅が後から変化した場合は自動で再構築（re-pin）する（50B 以上は HA `text` 文字数上限を超えるため MQTT raw 書込経路のみ保持） |
| 上記すべて以外（読取専用・幅未知プレースホルダー等） | `sensor` | enum ラベル、係数・固定スケール・公式 MRA 単位付きの 10 進数値（`Decimal` 厳密計算。積算 `kWh`/`m³` は `energy`/`water`/`gas` + `state_class=total`、残量・容量・計測 `L`/`Wh`/`W`/`%`/`°C`/`V`/`A` は `volume_storage`/`energy_storage`/`power`/`temperature`/`humidity`/`voltage`/`current` + `state_class=measurement`、範囲外や `0x7E` 計測不能センチネルは HA 数値エラー防止のため `"None"` で `unknown` 化）、`date` 型（`YYYY-MM-DD`）、ASCII 文字列（`0x8C`/`0x8D`）、6 桁 16 進（`0x8A`）、または生 hex 文字列 |

**ドメイン変更時のゴースト自動消去**:
ある EPC のエンティティ種別が設定変更等で変化した場合（例: `sensor` → `select`、`text` ↔ `sensor`）、同一 `unique_id` の現在ドメイン以外の全 Discovery トピックへ空の retained ペイロードを送信し、Home Assistant 側に古い重複エンティティが残ることを防ぐ。

### 7.2 Home Assistant 公式複合カード

生の EPC エンティティはそのまま残した上で、主要家電には操作性の高い公式複合カードを派生生成する（コマンド処理は単一 EPC と完全に同一の `write_policy`・レート制限・read-back・監査ゲートを共有する）。

- **家庭用エアコン（`0x0130` → `climate`）**:
  - `0x80`（電源 switch）・`0xB0`（運転モード select）・`0xB3`（設定温度 number）・`0xA0`（風量 select）がすべて操作可能な場合に生成する。
  - HVAC モードは MRA 公式ラベルと 1:1 対応（`自動`→`auto`, `冷房`→`cool`, `暖房`→`heat`, `除湿`→`dry`, `送風`→`fan_only`, 停止→`off`）。室温は `0xBB`（測定不可 `0x7E` は `None`）。監査ログの `source` は `"climate"`。
  - 機種ごとの差分（温度上下限、利用可能モード、一部モードの `0xB0` バイトコード差、風量段数・名称、`0xA3`/`0xA5` などのスイング／風向制御）は `[devices."<ip>".climate]`（または `[devices."<ip>|<eoj>".climate]`）で宣言的にカスタマイズできる（`min_temp`, `max_temp`, `modes`, `mode_codes`, `fan_modes`, `swing_modes`, `swing_horizontal_modes`）。`swing_*` は単一 EPC（`edt` 省略記法は `0xA3`）および複数 EPC の複合書込（`epcs` + 状態判定用 `match`）に対応し、参照する全 EPC が機器の Set マップかつ `write_policy` で許可されている場合のみ露出する。すべての書込は通常の SetC ゲート（レート制限・read-back・監査）を通過する。
- **空気清浄機（`0x0135` → `fan`）**:
  - `0x80`（電源 switch）と `0xA0`（風量 select）が操作可能な場合に生成する。
  - 連続する風量レベル（例: `レベル1`〜`レベル8`）は `percentage` スライダーに割り当て、自動運転ラベル（`換気風量自動状態` 等）は翻訳・改変せず `preset_mode` にそのまま割り当てる。監査ログの `source` は `"fan"`。
- **給湯機クラス（`water_heater`）を合成しない設計判断**:
  - Home Assistant の MQTT `water_heater` が要求する固定モード語彙（`eco` / `heat_pump` / `gas` 等 7 語）と ECHONET Lite 給湯系クラスの公式 enum（沸き上げ自動設定・沸き増しレベル・太陽光連携モード等）には 1:1 の公式対応が存在せず、無理な割り当ては意味の捏造になるため合成カードは作らず、公式ラベル付きの `switch` / `select` / `text` エンティティとして正確に公開する。

### 7.3 デバイス構造・メーカー自動解決・`quirks`・`vendor_fields`

- **デバイス関連付け**:
  - 既定（`group_by_node = false`）では各 `ip + EOJ` を個別の Home Assistant デバイス（`identifiers = ["elgawa:<ip>:<eoj>"]`）として登録し、`"via_device": "elgawa-bridge"`（文字列形式）でブリッジ親デバイス配下に接続する。`group_by_node = true` で物理 IP 単位への統合も可能。
- **メーカー名の自動解決**:
  - 設定優先順位は `manufacturer` 明示指定 > `mfr_code` 指定 > **機器から読み取った `0x8A`（会員 ID / メーカコード）または `0x83`（識別番号先頭 `0xFE` + 3B）を `data/mfr/list_code.xlsx` で起動時解決**。
- **機種別 `quirks`（`[devices."<ip>"]` / `[devices."<ip>|<eoj>"]`）**:
  - `name`（表示名接頭辞）、`room`（Web コンソール部屋グループ）、`model`（型番表示）、`transport`（`"unicast"` / `"multicast"` 固定）、`expect_setcres = false`（`SetCRes` を返さない機器での警告ログ抑制、監査記録は事実通り `"unicast-unconfirmed"` を維持）、`sync_delay_s`（状態反映が遅い機器への遅延再読取秒数）を設定できる。`ip|EOJ` 指定は IP 単位指定より優先される。
- **運用者宣言によるベンダー EPC 分解（`[[devices."<ip>|<eoj>".vendor_fields]]`）**:
  - 親ベンダー EPC が読取可能な場合に限り、指定された `offset` / `length` のバイト列を切り出して `uint`（ビッグエンディアン符号なし整数）または `hex` の読み取り専用センサー（`uid = elgawa-..._f<off>_<len>`）として公開する。ラベルと単位はすべて運用者の宣言に基づく。

---

## 8. MQTT 契約

### 8.1 トピック一覧（既定 `base_topic = "elgawa"`, `discovery_prefix = "homeassistant"`）

| 用途 | トピック | 仕様 |
|---|---|---|
| ブリッジ稼働状態 | `{base}/availability` | 起動時 `online`（QoS 1, retain）、終了時 `offline`。LWT は互換性のため **QoS 0, retain** `offline` |
| 機器別稼働状態 | `{base}/{ip}/{eoj}/availability` | `online` / `offline`（retain）。`offline_after_s` 秒間無応答で `offline` |
| EPC 状態 | `{base}/{ip}/{eoj}/{epc}/state` | retain。`vendor_fields` 派生センサーは `{base}/{ip}/{eoj}/{epc}/f<off>_<len>/state` |
| EPC 書込コマンド | `{base}/{ip}/{eoj}/{epc}/set` | QoS 1 購読（retained メッセージは再接続誤作動防止のため無視） |
| 複合カード制御 | `{base}/{ip}/{eoj}/climate/{mode\|temperature\|fan_mode\|swing_mode\|swing_horizontal_mode}`、`{base}/{ip}/{eoj}/fan/{percentage\|preset_mode}` | QoS 1 購読。対応するメンバー EPC の書込経路へ変換 |
| 手動更新・再スキャン | `{base}/{ip}/{eoj}/refresh`、`{base}/cmd/refresh`、`{base}/cmd/rescan` | `PRESS` 受信でプローブではなく厳密読取／探索を実行（60 秒 fresh ガード・30 秒全体スロットル付き） |
| MRA 更新確認 | `{base}/cmd/mra_update` | `CHECK` 受信で公式 MRA 配布ページを再検査・取得し、`elgawa-bridge-mra`（`update` ドメイン）の状態を更新 |
| HA Discovery 設定 | `{discovery_prefix}/<domain>/{base_slug}/{uid}/config` | retain JSON（QoS 1）。削除時は空ペイロードを送信。`switch` 等で破棄原因となる非互換の `icon` キーは付与しない |

すべてのエンティティはブリッジ稼働状態と機器別稼働状態の 2 トピックを `availability_mode: "all"` で参照するため、ブリッジ停止時や機器休眠時に古い値が操作可能のまま残らない。

---

## 9. 書込安全性（SetC ゲートと監査）

すべての書き込み要求（MQTT 単一エンティティ、`climate` / `fan` カード、内蔵 Web コンソール、CLI）は以下の単一パイプラインを通過する。

1. **同期バリデーション**:
   - 未知の機器、書込不可エンティティ、`write_policy` 拒否、型・範囲・バイト長不一致のペイロードは**ネットワーク送出前に即時拒否**し監査ログに記録する。
   - `write_policy` のクラス指定に `"*"` ワイルドカードを用いた場合も、無制限開放ではなく**機器自身の Set マップ掲載 EPC**（マップ非回答機器のみ MRA `accessRule.set`）のみが許可される。
2. **機器別レート制限と Coalesce（`set_min_gap_s`、既定 2.0 秒）**:
   - 同一機器への連続送信間隔を制御する。待機時間内に同一 EPC への新しい要求が到着した場合は**最新の意図 1 件に統合（coalesce）**し、置き換えられた要求も `audit = "coalesced"` として透過的に記録する（異なる EPC への要求は個別に順序保持して送出）。
3. **ユニキャスト優先送出と EOJ 衝突保護**:
   - 機器の通常の `transport` 分類にかかわらず、`SetC` はまず対象 IP の `:3610` へユニキャスト送出する。
   - 応答がない場合も直ちに同一 EPC を read-back して実効有無を確認する。同一 EOJ（例: `0x013001` のエアコン複数台）が LAN 上に複数存在する場合は、他機器への誤照射を防ぐためマルチキャスト `SetC` へのエスカレーションを厳格に抑止する（`unicast-unconfirmed` または `multicast-ambiguous` として記録）。
4. **SQLite 監査記録**:
   - 操作元（`mqtt`, `climate`, `fan`, `web`, `cli`）、対象、送信 16 進値、最終結果がすべて `audit` テーブルに記録され、CLI `audit` または Web コンソールから追跡できる。

---

## 10. 設定仕様（TOML）

実運用では `config/config.example.toml` を `config/config.toml` にコピーして使用する（`config/config.toml` は `.gitignore` 対象）。

```toml
[mqtt]
host = "192.0.2.10"
port = 1883
base_topic = "elgawa"
discovery_prefix = "homeassistant"
# username = "echonet_bridge"
# password = "secret"

[echonet]
port = 3610
multicast_group = "224.0.23.0"
scan_interval_s = 900
poll_interval_s = 300
poll_fast_s = 120
# poll_fast_by_ip = { "192.0.2.50" = 0 }
set_min_gap_s = 2.0
spec_topup = true
# scan_seed_ips = ["192.0.2.22"]
vendor_probe = true
offline_after_s = 900

[discovery]
group_by_node = false

[devices."192.0.2.20"]
room = "リビング"
model = "MODEL-AC1"

[write_policy]
default = "deny"
allow_classes = { "0x0130" = "*", "0x0135" = ["0x80", "0xa0"] }

[storage]
db_path = "var/registry.sqlite3"

[mra]
auto_update = false

[web]
enabled = false
host = "127.0.0.1"
port = 8080
ring = 800
```

---

## 11. 内蔵 Web コンソールと MRA 自動更新

### 11.1 縁側コンソール（`web/`）

`[web] enabled = true` で起動する軽量 Web コンソール:
- **構成**: 標準ライブラリ `ThreadingHTTPServer` を専用スレッドで動かし、HTTP ハンドラから `asyncio.run_coroutine_threadsafe` でブリッジ本体のイベントループへ安全に橋渡しする。
- **機能**: `/api/summary`, `/api/devices`（`[devices.*].room` による部屋グループ表示対応）, `/api/device`, `/api/audit`, `/api/log`, `/api/events`（SSE ライブログ配信・過去ログ遡及リングバッファ付き）、および手動 `scan` / `refresh` / `set` / `mra` 操作を提供する。
- **ログ保全**: `RingSink` をルートロガーへ追加する前に `ensure_console_logging()` で標準ストリームハンドラを冪等に構成し、コンソールログ出力の消失を防ぐ。

### 11.2 MRA 自動更新（`spec/mra_update.py`）

- 公式配布ページ（`https://echonet.jp/spec_mra_rr3/`）上の `MRA_v*.zip` リンクから最新リリース版数を判定し、ローカルより新しい版が存在すれば展開ディレクトリへ取得する。
- 稼働中のエンティティ定義の一斉変化（Discovery チャーン）を避けるため hot-swap は行わず、**次回起動時に最新版データセットを自動選択**する。状態は Home Assistant の `update` エンティティ（「MRA 版」）として公開される。

---

## 12. デプロイ形態（Docker / HAOS アドオン）

1. **Docker コンテナ（ルート `Dockerfile` + `deploy/entrypoint.sh`）**:
   - リポジトリルートの単一 `Dockerfile` から `src/elgawa/` を直接ビルドする（重複ミラーなし）。
   - ECHONET Lite のマルチキャスト（`224.0.23.0`）受信と送信元ポート `:3610` 通信のため、Linux ホスト上で `network_mode: host`（または家電と同一 L2 の `macvlan`）を使用する。
   - `/config/config.toml`（または環境変数 `ELGAWA_CONFIG`）をマウントすると `addon-config --config-in` 経由で `/data` 永続化設定を自動適用して起動する。
2. **Home Assistant OS（HAOS）アドオン（`ha-addons/elgawa/`）**:
   - `config.yaml` で `host_network: true`, `services: ["mqtt:need"]`, `backup: cold` を宣言し、単一文字列オプション `config_toml` でサイト設定を受け取る（ビルド済みマルチアーキテクチャイメージを `image` で参照する構成）。
   - `addon-config` CLI が `/data/options.json` を検証・正規化して `/data/config.toml` を出力する（`storage.db_path = "/data/registry.sqlite3"` 強制、`mqtt.host` 未指定時のみ `core-mosquitto` 既定、`[mra]`・`[web]` 既定注入）。
   - コンテナイメージには第三者参照データを同梱せず、起動時に `/data/mra` および `/data/mfr/list_code.xlsx`（`ELGAWA_MFR_XLSX`）が未配置であれば自動取得して永続化する。以降は起動時の MRA 更新チェック（`auto_update = true`）で最新版を追従する。取得元 URL・抽出パターンは `[mra]`（`page_url` / `zip_url` / `href_pattern` / `mfr_url`）および環境変数（`ELGAWA_MRA_*` / `ELGAWA_MFR_URL`）で上書き可能。

---

## 13. セキュリティ

- **LAN 境界**: ECHONET Lite 規格自体には認証・暗号化がないため、家電と同じ IoT VLAN / 信頼済みホーム LAN 内でのみ運用し、ルータ等で外部からの UDP `:3610` 到達を遮断する。
- **MQTT / Web コンソール**: MQTT ブローカーの認証（`username` / `password`）に対応。内蔵 Web コンソールには認証がないため、ローカルバインド（`127.0.0.1`）または信頼できる LAN 内限定で利用する。
- **誤操作防止**: ブリッジ自身の `write_policy` と機器 Set マップ検証・レート制限により、不正値やマルチキャスト誤照射を送信前に遮断する。

---

## 14. テスト構成

`PYTHONPATH=src python -m unittest discover -s tests` で全単体・結合テストを実行できる（外部ネットワーク不要、ループバック UDP シミュレータ＋インプロセス模擬ブローカー使用）。

| テスト対象 | 主な検証内容 |
|---|---|
| `test_codec.py` / `test_spec_pipeline.py` | Format 1 フレーム往復、`Get_SNA` 部分回収、プロパティマップ 2 形式・破損耐性 |
| `test_spec_port_routing.py` / `test_multicast_attribution.py` | `:3610` 宛先フォールバック、同一 EOJ マルチキャスト応答の送信元 IP 帰属 |
| `test_mra.py` / `test_mra_update.py` | 公式 MRA ロード、版数比較・ダウンロード展開・オフライン耐性 |
| `test_mqtt_codec.py` / `test_mqtt_client.py` | MQTT 3.1.1 パケットエンコード・再接続・QoS 0/1・retained 制御 |
| `test_registry.py` / `test_config.py` / `test_addon_config.py` | SQLite WAL 永続化・マイグレーション、TOML 検証、`addon-config` テーブル配列往復 |
| `test_m1_mapping.py` / `test_vendor_probe.py` / `test_e2e_classes.py` | 全エンティティ導出、`climate`/`fan` カード、レート制限・coalesce、`vendor_fields`、MRA 全 55 クラス＋未知クラスの起動スモーク |
| `test_web.py` / `test_e2e_sim.py` | 内蔵 Web コンソール REST/SSE/SET 監査、シミュレータ結合動作 |

---

## 15. 既知のプロトコル制約・運用上の注意点

| 項目 | 内容とブリッジ側の対策 |
|---|---|
| IP アドレス依存（D5） | `unique_id` は `ip + EOJ` から決定されるため、DHCP サーバー側で家電の IP アドレス固定（静的リース）を行うことを推奨する |
| 機器の休眠ウィンドウ・遅延反映 | エアコン内蔵 Wi-Fi モジュールや給湯ゲートウェイには、停止中に一時無応答となる機種や、`SetC` 受理から状態値（`0x80` 等）の反映まで数分を要する機種がある。ブリッジは楽観更新を行わず read-back と定期ポーリングで実状態を反映し、`expect_setcres` / `sync_delay_s` で調整できる |
| 自発通知（INF）の非送信機種 | プロパティマップ上 `inf` 対応と宣言していても実際には状態変化通知を送出しない機器が存在するため、定期ポーリング（fast / slow tier）を併用して整合性を保つ |
| 複数コントローラ併用時の負荷 | 同一 LAN 上で他の ECHONET Lite コントローラや別ブリッジを併用すると機器側への総ポーリング頻度が増加するため、重複ポーリングの抑制または `poll_fast_by_ip` による調整を推奨する |

---

## 16. 参考リンク

- ECHONET コンソーシアム — <https://echonet.jp/>
- 公式 ECHONET Lite 仕様書 Ver.1.14（英語版） — <https://echonet.jp/spec_v114_lite_en/>
- 公式 Machine Readable Appendix（MRA） — <https://echonet.jp/spec_mra_rr3/>
- KAIT MRAViewer — <https://github.com/KAIT-HEMS/mraviewer2>
- Home Assistant MQTT Integration（Discovery 仕様） — <https://www.home-assistant.io/integrations/mqtt/>
- scottyphillips/echonetlite_homeassistant — <https://github.com/scottyphillips/echonetlite_homeassistant>
- takecccc/homeassistant-echonetlite-jp — <https://github.com/takecccc/homeassistant-echonetlite-jp>
- banban525/hassio-echonetlite2mqtt — <https://github.com/banban525/hassio-echonetlite2mqtt>
- kanwhoa/echonet2ha — <https://github.com/kanwhoa/echonet2ha>
- echonet-lite.js — <https://www.npmjs.com/package/echonet-lite>
- node-echonet-lite — <https://github.com/futomi/node-echonet-lite>
- nogu3/enl — <https://github.com/nogu3/enl>
