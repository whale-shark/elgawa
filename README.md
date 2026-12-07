# elgawa — ECHONET Lite ↔ Home Assistant MQTT ブリッジ

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
![Zero Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)

**elgawa**（えりがわ：eL + 縁側）は、ホーム LAN 上の ECHONET Lite 対応家電を MQTT Discovery 経由で Home Assistant に接続するスタンドアロンブリッジです。

Python 3.11+ の標準ライブラリ（`asyncio`・`sqlite3`・`tomllib` 等）のみで動作し、外部パッケージ（`pip` 依存）を一切必要としません。単体プロセス・Docker コンテナ・Home Assistant OS（HAOS）アドオンのいずれの形態でも同一コードベースで稼働します。

---

## 主な特徴

- **外部依存ゼロ（Pure Python 3.11+）**
  - ECHONET Lite v2 フレーム codec、内蔵 MQTT 3.1.1 クライアント（QoS 0/1・LWT・自動再接続）、SQLite WAL レジストリ、Web コンソールまで標準ライブラリのみで完結します。
- **自動発見と即時復元（Warm Start）**
  - 定期／オンデマンドのマルチキャスト探索（`224.0.23.0:3610`）、機器発 INF の受動観測、ユニキャスト探索シード（`scan_seed_ips`）を併用。発見済み機器と属性マップは SQLite に永続化され、再起動時は再インタビューなしで即座に retained state を復元します。
- **公式 MRA データセットに基づくデータ駆動マッピング**
  - ECHONET コンソーシアム公開の Machine Readable Appendix（MRA）および企業コード一覧（`list_code.xlsx`）を実行時に読み込み、全クラス共通で `sensor` / `switch` / `select` / `number` / `text` エンティティを自動導出します。
  - **HA 公式複合カード**: 家庭用エアコン（`0x0130` → `climate`）、空気清浄機（`0x0135` → `fan`）を自動構成します。
  - **エネルギー計測対応**: 電力量・水流量・ガスメータや太陽光発電・蓄電池・V2H 等の係数・固定倍率換算を行い、Home Assistant の Energy ダッシュボードに適した `device_class` / `state_class` を付与します。
  - **MRA 更新チェック**: 公式配布ページの版数を検査・取得し、Home Assistant 上の `update` エンティティから版数確認や再チェックを実行できます。
- **安全な書き込みゲート（SetC）と監査ログ**
  - 既定 `deny` の `write_policy` と機器自身の Set プロパティマップを権威として書き込み可否を判定。
  - 機器ごとの送信間隔制限（`set_min_gap_s`）と連続操作の最新値統合（coalesce）、ユニキャスト優先送信＋即時 read-back 確認、SQLite `audit` テーブルへの全操作記録を備えます。
- **機種別 `quirks` と `vendor_fields` 拡張**
  - `config.toml` の `[devices]` で機器・EOJ 単位の表示名、部屋グループ（`room`）、型番、通信方式固定（`transport`）、SetCRes 非応答許容（`expect_setcres`）、遅延再読取（`sync_delay_s`）を宣言できます。
  - 公開仕様外のベンダー独自 EPC（`0xF0–0xFE`）は生 hex センサーとして可視化でき、`[[devices."ip|EOJ".vendor_fields]]` の宣言により任意バイト範囲を読み取り専用センサーとして切り出せます。
- **内蔵 Web コンソール（縁側コンソール）**
  - `[web]` を有効化すると、Home Assistant を介さずブラウザ単体で機器一覧（部屋別グループ表示）・EPC エクスプローラ・SSE ライブログ・手動スキャン／状態更新・SET 操作・監査履歴を確認できます。

---

## 必要要件

- **Python**: 3.11 以上（3.12 推奨）
- **MQTT ブローカー**: Mosquitto 等（Home Assistant の公式 MQTT インテグレーションが接続しているもの）
- **ネットワーク**: 対象の ECHONET Lite 機器と同一 L2 サブネット上で UDP `:3610` の送受信およびマルチキャスト `224.0.23.0` の受信が可能であること（機器の IP アドレスは DHCP 固定割当を推奨）

---

## クイックスタート

### 1. 公式参照データの取得（推奨）

MRA データセットおよびメーカーコード一覧は第三者著作物のためリポジトリには同梱していません。初回セットアップ時に取得スクリプトを実行してください。

```bash
python tools/fetch_mra.py   # 公式 MRA データセットを data/mra/ に取得・展開
python tools/fetch_mfr.py   # 公式企業コード一覧（list_code.xlsx）を data/mfr/ に取得
```

### 2. 設定ファイルの作成

テンプレートをコピーし、接続先 MQTT ブローカーのアドレスや書き込み許可ポリシーを設定します。

```bash
cp config/config.example.toml config/config.toml
# config/config.toml の [mqtt].host 等を環境に合わせて編集
```

### 3. ブリッジの起動

```bash
# 常駐ブリッジとして起動（発見 → 登録 → HA Discovery 公開 → 継続監視）
PYTHONPATH=src python -u -m elgawa serve --config config/config.toml

# 短時間の動作確認（例: 120 秒間だけ実行して終了）
PYTHONPATH=src python -m elgawa serve --config config/config.toml --oneshot 120
```

`pip install -e .` で編集可能インストールした場合は、`elgawa serve --config config/config.toml` として直接実行できます。

### 4. CLI サブコマンドでの単体確認

MQTT ブローカーなしで LAN スキャンや個別プロパティの読み書き・フレーム観察を行えます（常駐ブリッジ停止中に実行してください）。

```bash
# LAN 上の機器を探索し JSON レポートを出力
PYTHONPATH=src python -m elgawa scan --out scan-report.json

# 自発通知（INF）やフレームのライブ観察（60 秒）
PYTHONPATH=src python -m elgawa watch --duration 60

# 個別 EPC の読み取り（PowerShell ではカンマ区切りを引用符で囲むこと）
PYTHONPATH=src python -m elgawa get --target 192.0.2.20 --eoj 013001 --epc "0x80,0xB0,0xB3"

# SetC 監査ログの表示
PYTHONPATH=src python -m elgawa audit --config config/config.toml
```

---

## 設定の概要（`config/config.toml`）

詳細はコメント付きのテンプレート [config/config.example.toml](config/config.example.toml) を参照してください。

| セクション | 主な項目 | 説明 |
|---|---|---|
| `[mqtt]` | `host`, `port`, `username`, `password`, `base_topic`, `discovery_prefix` | MQTT ブローカー接続設定と Home Assistant Discovery プレフィックス（既定 `homeassistant` / `elgawa`） |
| `[echonet]` | `port`, `multicast_group`, `scan_interval_s`, `poll_interval_s`, `poll_fast_s`, `poll_fast_by_ip`, `set_min_gap_s`, `spec_topup`, `scan_seed_ips`, `vendor_probe` | UDP `:3610` 通信設定、2 層ポーリング周期、レート制限、ユニキャスト探索シード、ベンダー範囲初期走査 |
| `[discovery]` | `group_by_node` | 既定 `false`（EOJ 単位で個別デバイス化し `via_device` でブリッジへ紐付け）。`true` で IP 単位に統合 |
| `[devices."<ip>"]` / `[devices."<ip>\|<eoj>"]` | `name`, `room`, `model`, `manufacturer`, `mfr_code`, `transport`, `expect_setcres`, `sync_delay_s`, `vendor_fields` | 機器・EOJ 別の表示名／部屋分類／型番上書き、通信 quirks、ベンダー EPC サブフィールド宣言 |
| `[write_policy]` | `default`, `allow_classes` | 書き込み許可ポリシー（既定 `"deny"`。クラス別に許可 EPC リストまたは機器 Set マップ準拠の `"*"` を指定） |
| `[storage]` | `db_path` | SQLite レジストリの保存先（既定 `var/registry.sqlite3`） |
| `[mra]` | `auto_update`, `download_dir`, `search_dirs` | 起動時の公式 MRA 更新確認・ダウンロード設定 |
| `[web]` | `enabled`, `host`, `port`, `ring` | 内蔵 Web コンソール（縁側コンソール）の有効化と待受アドレス |

---

## HAOS アドオン / Docker での運用

- **Home Assistant OS（HAOS）アドオン**: `ha-addons/elgawa/` をアドオンリポジトリとして利用できます。起動時の MRA・メーカー表自動取得、`host_network: true`、Mosquitto サービス連携（`services: [mqtt:need]`）、`/data` 永続化に対応しています。導入・移行手順は [docs/haos-addon.md](docs/haos-addon.md) および [ha-addons/README.md](ha-addons/README.md) を参照してください。
- **Docker / Docker Compose**: ルートの `Dockerfile` から `src/elgawa/` を直接ビルドします（重複ソースなし）。ECHONET Lite のマルチキャスト（`224.0.23.0`）と UDP `:3610` を家電と同一 L2 で送受信するため、Linux ホスト上で `network_mode: host` を指定し、`config.toml` を `/config/config.toml:ro`、永続データディレクトリを `/data` にマウントして起動します（SQLite・MRA・メーカー表は自動的に `/data` へ永続化されます）。GitHub Actions（`.github/workflows/docker.yml`）に `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` シークレットを設定すると、`main` プッシュ時は `edge`、`vX.Y.Z` タグ時は `X.Y.Z` / `X.Y` / `latest` のマルチアーキテクチャ（`linux/amd64`, `linux/arm64`）イメージが自動公開されます。

---

## テストと付属ツール

単体テストはループバック上の内蔵シミュレータとミニ MQTT ブローカーで完結し、実機や外部ネットワークなしで実行できます（実行前に `python tools/fetch_mra.py` で MRA を配置してください）。

```bash
PYTHONPATH=src python -m unittest discover -s tests
```

`tools/` 配下の補助スクリプト:

| スクリプト | 用途 |
|---|---|
| `tools/fetch_mra.py` | 公式 MRA データセットの取得・展開・SHA-256 記録 |
| `tools/fetch_mfr.py` | 公式メーカーコード一覧（`list_code.xlsx`）の取得 |
| `tools/devices.py` | ローカル SQLite レジストリの登録機器・現在値・最終変化時刻の一覧表示 |
| `tools/epc_probe.py` | 指定機器への単発 EPC 読み取りプローブ（GET のみ） |
| `tools/mqtt_probe.py` | MQTT ブローカーの購読・疎通確認ツール |
| `tools/noop_check.py` | 書き込み可能エンティティの列挙および現在値再送（no-op SET）による経路検証 |
| `tools/vendor_block.py` | Home Assistant 履歴 API を用いたベンダー EPC バイト列の挙動分類（読み取り専用） |
| `tools/vendor_watch.py` | Home Assistant 上の `0xF0–0xFE` エンティティの変化回数集計（読み取り専用） |
| `tools/ha_check.py` | Home Assistant 側の登録状態とローカルレジストリの整合検証（読み取り専用） |
| `tools/version_check.py` | `pyproject.toml`・`src/elgawa/__init__.py`・`ha-addons/elgawa/config.yaml` のバージョン一致検査（`--tag` で Git タグ照合） |
| `tools/bump_version.py` | 上記 3 ファイルのバージョン番号を一括更新（例: `python tools/bump_version.py 1.1.0`） |

---

## ドキュメント・リポジトリ構成

- [構成・仕様書（docs/architecture.md）](docs/architecture.md) — アーキテクチャ、プロトコル処理、マッピング仕様、MQTT 契約、書き込み安全設計
- [HAOS アドオン導入・移行手順（docs/haos-addon.md）](docs/haos-addon.md) — HAOS / Supervised 環境への導入手順と注意点

```text
elgawa/
├── Dockerfile                   # 共通コンテナイメージ定義（Docker / Compose / HAOS アドオン）
├── config/
│   └── config.example.toml      # 設定ファイル雛形（config/config.toml にコピーして使用）
├── deploy/                      # コンテナ起動スクリプト（entrypoint.sh）・Compose 参考構成
├── docs/
│   ├── architecture.md          # アーキテクチャ・仕様書
│   └── haos-addon.md            # HAOS アドオン導入・移行ガイド
├── ha-addons/
│   └── elgawa/                  # Home Assistant OS アドオン一式
├── src/elgawa/
│   ├── core/                    # ECHONET Lite v2 フレーム codec・ESV 定義
│   ├── net/                     # UDP :3610 エンドポイント・発見・インタビュー・プローブ
│   ├── model/                   # ノード・機器データモデル
│   ├── store/                   # SQLite レジストリ・SetC 監査ログ（WAL）
│   ├── spec/                    # 公式 MRA ローダ・更新管理・メーカーコード解決・EDT 変換
│   ├── mapping/                 # EPC → HA エンティティ・climate/fan 複合カード導出
│   ├── ha/                      # Home Assistant MQTT Discovery ペイロード生成
│   ├── mqtt/                    # 内蔵 MQTT 3.1.1 クライアント
│   ├── web/                     # 内蔵 Web コンソール（REST API + SSE + 単一 HTML UI）
│   ├── app/                     # 常駐ブリッジ本体（scan / poll / SetC ゲート / INF）
│   ├── cli/                     # CLI（serve / scan / watch / get / set / audit / addon-config）
│   └── sim/                     # テスト・動作確認用 ECHONET Lite ノードシミュレータ
├── tests/                       # 単体・結合テストスイート（unittest）
├── tools/                       # データ取得・検証・ミラー同期スクリプト群
├── LICENSE                      # MIT ライセンス
├── CONTRIBUTING.md              # コントリビューションガイド
└── SECURITY.md                  # セキュリティポリシー
```

---

## コントリビューション・セキュリティ

- バグ報告やプルリクエストの手順・設計原則は [CONTRIBUTING.md](CONTRIBUTING.md) を参照してください。
- 運用上のセキュリティ境界および脆弱性の報告手順は [SECURITY.md](SECURITY.md) を参照してください。

## ライセンス・第三者データ・商標について

- 本ソフトウェアのソースコードは [MIT License](LICENSE) の下で公開されています。
- 実行時に取得・参照する公式 MRA（Machine Readable Appendix）データセットおよび企業コード一覧（`list_code.xlsx`）の著作権はエコーネットコンソーシアム／神奈川工科大学に帰属します。これらの第三者データは本リポジトリおよびコンテナイメージには同梱していません。
- 「ECHONET」および「ECHONET Lite」は一般社団法人エコーネットコンソーシアムの登録商標です。本ソフトウェアは公開仕様に基づく非公式のオープンソース実装であり、エコーネットコンソーシアムの公式プロジェクトまたは認証製品ではありません。
