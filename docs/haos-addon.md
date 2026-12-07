# HAOS アドオン導入・移行手順

本ドキュメントでは、`ha-addons/elgawa/` に同梱されている Home Assistant OS（HAOS）アドオンの導入手順、およびスタンドアロン版（PC / Docker）からの移行手順を説明します。

マニフェスト（`ha-addons/elgawa/config.yaml`）は公式の Home Assistant Add-on 設定リファレンスに準拠しており、`services: [mqtt:need]`・`host_network: true`・`backup: cold` を使用します。

## 0. 前提

- Home Assistant OS（または Supervised インストール）
- MQTT ブローカー: Mosquitto アドオン（既定）。外部ブローカーを使う場合は `config_toml` の `[mqtt] host` にその IP アドレスまたはホスト名を指定します（空欄の場合のみサービスエイリアス `core-mosquitto:1883` が自動設定されます）。
- ECHONET Lite 機器と Home Assistant ホストが同一 L2 サブネット上にあること。

## 1. リポジトリのホスティングとコンテナイメージ

アドオンリポジトリは **Git リポジトリとして到達可能な URL**（GitHub / GitLab / 任意の Git サーバー）である必要があります。コンテナイメージはリポジトリルートの `Dockerfile` から `src/elgawa/` を直接ビルドし、GitHub Actions（`.github/workflows/docker.yml`）経由でマルチアーキテクチャイメージとして公開します（`ha-addons/elgawa/` 配下にソースの重複コピーは置きません）。

HAOS アドオンストアからビルド済みイメージを利用する場合は、`ha-addons/elgawa/config.yaml` の `image` フィールドに公開先イメージ名（例: `<dockerhub_user>/elgawa`）を設定します。また、リリース前に以下でバージョン番号の整合（`pyproject.toml` / `src/elgawa/__init__.py` / `ha-addons/elgawa/config.yaml`）を確認してください。

```bash
python tools/version_check.py
```

なお、`data/`（© KAIT / ECHONET コンソーシアムの参照データ）は `.gitignore` により Git リポジトリにもコンテナイメージにも含めない設計です。**ブリッジ起動時にローカル未配置であれば、公式配布元から MRA データセットとメーカーコード表を `/data/` 配下へ自動取得**します（オフライン環境での起動時も警告のみで継続します）。

## 2. インストール

1. Home Assistant の **設定 → デバイスとサービス → アドオン → アドオンストア → 右上メニュー → リポジトリ** に Git リポジトリ URL を追加します。
2. ストアに表示される **「elgawa — ECHONET Lite 縁側」**（slug: `elgawa`）をインストールします。
3. 「設定」タブの `config_toml` に **TOML 形式の設定内容を貼り付け**て保存します（スタンドアロン運用で使っていた `config/config.toml` をそのまま貼り付け可能です。実行時に正規化されるため、コメント付きの原本は手元のバックアップで保管してください）。

## 3. 起動と設定の優先順位

- `entrypoint.sh` は起動時に `/data/options.json` を `addon-config` サブコマンドで `/data/config.toml` へ変換し、`serve` プロセスへ `exec` します。
- アドオン環境向けに自動調整される項目は以下の通りです:
  - `storage.db_path` → `/data/registry.sqlite3`（Supervisor の永続領域。アドオン更新や HA バックアップの対象となり、`backup: cold` により SQLite の整合性を保護します）
  - `mqtt.host` が**未指定（空）のときだけ** → `core-mosquitto:1883`（Mosquitto アドオンのサービスエイリアス）。`config_toml` に明示指定がある場合はその値が優先されます。
- マニフェストは `host_network: true`（マルチキャスト `224.0.23.0` と UDP `:3610` を LAN に直接バインドするため）と `services: [mqtt:need]`（ブローカー起動順序の保証）を宣言しています。

### 3.5 MRA 参照データセット・メーカーコード表の自動管理

- **起動時自動取得と永続化**:
  1. **初回起動時（未配置のとき）**: コンテナイメージ内には第三者参照データを同梱しません。ブリッジ起動時に `/data/mra` に MRA データセットが無い場合、および `/data/mfr/list_code.xlsx`（`ELGAWA_MFR_XLSX`）にメーカーコード表が無い場合、公式配布元から自動取得して即座に読み込みます。
  2. **定常起動時（更新チェック）**: `addon-config` が `[mra]`（`auto_update = true`、`download_dir = "/data/mra"`、`search_dirs = ["/data/mra/unpacked"]`）を既定注入します。起動時に公式配布ページを検査し、新しい版があれば永続領域 `/data/mra` へダウンロードします。
  3. **選択**: `spec/mra` は検索対象ディレクトリ内の最新 `MRA_v*` を選択します（更新ダウンロードした新版の適用は次回のアドオン再起動時となります）。
- **HA からの確認**: ブリッジデバイスの `update` エンティティ「MRA 版」で導入済み／最新版数の確認および再チェック（CHECK）を実行できます。
- **取得元 URL の上書き**: 公式サイトの URL や HTML 構造が変わった場合でも、`config_toml` の `[mra]`（`page_url`・`zip_url`・`href_pattern`・`mfr_url`）または環境変数（`ELGAWA_MRA_PAGE_URL`・`ELGAWA_MRA_ZIP_URL`・`ELGAWA_MRA_HREF_PATTERN`・`ELGAWA_MFR_URL`）でコード修正・イメージ再ビルドなしに取得元を切り替えられます（`zip_url` を指定すると HTML 解析をスキップして直接 ZIP を取得します）。
- **オフライン耐性**: インターネット未接続や検査失敗時もブリッジの LAN 運用には影響しません（offline-first）。

### 3.6 内蔵 Web コンソール（縁側コンソール）

- アドオンでは既定で `[web]`（`enabled = true`, `host = "0.0.0.0"`, `port = 8080`）が注入されます。`host_network: true` のため、ブラウザから **`http://<Home Assistant の IP>:8080`** で直接アクセスできます。
- Home Assistant を介さずに、機器一覧（部屋グループ表示）・EPC エクスプローラ・SSE ライブログ・手動 scan/refresh・MRA 再検査・SET 操作を行えます。
- **SET は Home Assistant 経由と同一の安全ゲート**（`write_policy` → レート制限 → read-back → 監査）を通過し、監査ログには `source = "web"` として記録されます。
- Web コンソール自体に認証機構はないため、**信頼できる LAN 内専用**で利用してください（不要な場合は `config_toml` 側で `[web] enabled = false` または `host = "127.0.0.1"` を指定できます）。

## 4. スタンドアロン版からのデータ引き継ぎ（任意）

スタンドアロン版の `var/registry.sqlite3` をアドオンの `/data/registry.sqlite3` へコピーすると、登録済み機器や監査履歴をそのまま引き継いで warm start できます。コピーしない場合も初回スキャンとインタビューにより自動再構築され、`unique_id`（`elgawa-<ip>_<eoj>_<epc>`）が決定論的であるため Home Assistant 側の既存エンティティ ID や長期統計履歴はそのまま継続します。

## 5. 二重稼働・併用時の注意

- `base_topic`（既定 `elgawa`）が同一のまま**スタンドアロン版ブリッジと HAOS アドオンを同時に稼働させると、同じ `unique_id` の retained discovery / state トピックを奪い合います**。移行時は必ず旧インスタンスを停止してからアドオンを起動してください。
- 他の ECHONET Lite コントローラや別系統のブリッジソフトウェアを同一 LAN 上で併用する場合、MQTT トピックが競合しなくても家電側への総ポーリング頻度が増加します。機器ファームウェアの負荷を避けるため、不要な重複ポーリングは停止するかポーリング間隔を調整してください（本ブリッジの 60 秒直列化・fast 120 秒フロアは単一インスタンス内での保護です）。

## 6. ロールバック

アドオンを停止し、スタンドアロン版ブリッジを再起動するだけで元の運用へ戻せます（アドオン側の `config_toml` 設定は保持されます）。
