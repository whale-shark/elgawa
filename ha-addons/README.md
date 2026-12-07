# elgawa — Home Assistant アドオンリポジトリ

Home Assistant の **設定 → デバイスとサービス → アドオン → アドオンストア → 右上メニュー → リポジトリ** からこのリポジトリ URL を追加すると、ストアに **「elgawa — ECHONET Lite 縁側」** アドオンが表示されます。

## コンテナイメージとバージョン管理

コンテナイメージはリポジトリルートの `Dockerfile` から `src/elgawa/` を直接ビルドして Docker Hub へマルチアーキテクチャ（`linux/amd64`, `linux/arm64`）公開する単一ソース構成です（`ha-addons/elgawa/` 配下にソースの重複コピーは置きません）。

HAOS アドオンとしてビルド済みイメージを配布する場合は、`ha-addons/elgawa/config.yaml` の `image` フィールドに公開先イメージ名（例: `<dockerhub_user>/elgawa`）を設定してください。バージョン番号の整合は以下で検査できます。

```bash
python tools/version_check.py
```

## 公式参照データ（MRA・メーカーコード表）の扱い

`data/` 配下の公式参照データ（MRA データセットおよびメーカーコード表、© KAIT / ECHONET コンソーシアム）は第三者著作物のため、Git リポジトリにもコンテナイメージにも同梱しません。

- **初回起動時の自動取得**: 起動時に永続領域 `/data/mra`（MRA）および `/data/mfr/list_code.xlsx`（メーカーコード表、`ELGAWA_MFR_XLSX`）が未配置であれば、公式配布元から自動取得して即座に読み込みます（オフライン時は警告のみで継続）。
- **実行時自動更新**: `addon-config` が `[mra]` の既定設定を注入するため、起動時に公式ページを確認して新しい版があれば永続領域 `/data/mra` へダウンロードします（検索ディレクトリ内の最新版は**次回起動時**に適用）。
- Home Assistant のブリッジ機器上に作成される `update` エンティティ「MRA 版」から、インストール済み版・最新版の確認および再チェックを実行できます。

## 動作仕様

- **ネットワーク**: ホストネットワーク（`host_network: true`）で動作します（ECHONET Lite のマルチキャスト `224.0.23.0` と UDP `3610` で LAN に直接到達するため）。
- **MQTT ブローカー**: `services: [mqtt:need]` を宣言しています。サイト設定で別のブローカーを指定しない限り、Mosquitto アドオンのサービスエイリアス `core-mosquitto` へ接続します。
- **永続化とバックアップ**: デバイスレジストリは `/data/registry.sqlite3` に保存され、Home Assistant のバックアップ対象になります（`backup: cold` により SQLite の整合性を保持）。
- **設定**: 単一の `config_toml` オプションにスタンドアロン版と同一の `config.toml` をそのまま記述できます。

詳細な導入・移行手順は [docs/haos-addon.md](../docs/haos-addon.md) を参照してください。
