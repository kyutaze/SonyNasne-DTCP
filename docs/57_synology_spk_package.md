# 57. Synology DSM パッケージ (.spk) 化 — 設計と実装

対象: `tools/dtcpip-rescue` の録画救出を Synology NAS 上で Docker なしに
動かす DSM 7 向け `.spk` パッケージ (`synology/`)。
状態: マネージャ/ワーカー/キュー/Web UI と .spk 骨格は実装・単体検証済み。
同梱 Python (armv7) のクロスビルドは成功し、完全版 .spk (26.6 MiB) を組み立て済み (§8)。
実機 (DSM) へのインストール検証は未実施。

## 1. 要件と確定方針

- バックグラウンド常駐、キュー追加・削除、救出プロセスとタスク管理
  プロセスの分離、Docker 除外、最低限の DSM 環境でも動作。
- DSM 7 系できる限り全部。`os_min_ver="7.1-42962"` (7.1 下限)。
  理由: FHS (`var`/`tmp`/`home`、data-share symlink) が揃うのが
  7.0-41201 以降であり、7.0 ちょうどを下限にすると一部が使えない。
  spksrc の既定ツールチェーンも 7.1 で、x15 世代以前 (最終 DSM が
  7.1) まで拾える。7.2 下限に上げる利点は本件では無い。6 系は対象外。
- Python + 依存を `package.tgz` に同梱する (数十 MB 可)。
  DSM 同梱 Python は 3.8 系で pip も無く、pydtcpip の要求
  (Python 3.13+) を満たさないため使えない。SynoCommunity の
  python パッケージへの依存は利用者手順が増えるため採らない。
- マネージャ常駐 (キュー管理 + Web UI、内蔵 HTTP、自前認証) /
  救出ワーカーはジョブごと子プロセス。ファイルキュー
  (`var/` 配下 JSON + rename 状態遷移、進捗 JSON)。同時実行既定 1。
- 保存先は `conf/resource` の data-share worker で専用共有フォルダを
  作成し、wizard で名前変更可。
- 資格情報は Web UI 登録 → `var/` 配下 0600、値は再表示しない
  (有無・桁数のみ)。マネージャはパスを渡すだけ。
- 権限 `run-as: package`。`start-stop-status` で自動開始。
  root を要求する未署名パッケージは通常の手動インストールでは
  入らないため、root 不要の設計が前提になる。

## 2. 関門確認 (実行環境)

- spksrc には `cross/python314` (3.14.10) があり arch 制限の記載は
  無い。`python313` は現行 spksrc に無い。よって同梱は 3.14。
- PyPI の cryptography armv7l wheel は manylinux_2_31
  (glibc 2.31 要求) で、DSM 7.1 ツールチェーンの glibc 2.26 に
  合わない見込み。aiohttp / multidict / yarl / frozenlist /
  pydantic-core は cp313 manylinux2014_armv7l wheel があるが
  cp314 では揃わず、propcache は musllinux のみ。
  よって依存は spksrc crossenv でのクロスビルドが本線。
- spksrc 内の実績: `spk/flexget` が python314 向けに
  cryptography==50.0.2 と pydantic_core==2.50.5 を crossenv で
  ビルドしている (Rust 1.88 以上 + binutils 2.30 overlay、
  `cross/openssl3` 依存、cryptography にはバージョン付き
  Python include パスの CFLAGS)。`spk/homeassistant` は
  aiohttp / multidict / yarl / frozenlist / propcache /
  pydantic_core / cryptography の crossenv 実績を持つ。
  本件の依存集合はこの範囲に収まる。
- pydtcpip v1.0.3 の依存 (uv.lock 実測): aiohttp 3.14.5、
  cryptography 50.0.2、ecdsa 0.19.2、ifaddr 0.2.0、
  pydantic 2.14.3 (pydantic-core 2.50.4)、pydantic-settings
  2.16.3、rich 15.0.0、typer 0.29.1、textual 8.2.8。
  textual は `pydtcpip/tui/` からのみ遅延 import されるが、
  完全性のため同梱する。Windows 専用 (colorama, mslex) と
  開発用依存は除く。

## 3. .spk 構造と識別子

`.spk` は tar: `INFO`、`PACKAGE_ICON.PNG` / `PACKAGE_ICON_256.PNG`、
`package.tgz`、`scripts/`、`conf/` (`privilege`, `resource`)、
`WIZARD_UIFILES/`。`package.tgz` は
`/var/packages/<pkg>/target/` に展開される。

表示名と DSM アプリ ID は確定。他は仮置き。共有フォルダは固定せず、インストール wizard で既存から選択、または新規名を入力して作成する (install_uifile.sh が既存フォルダを列挙し、編集可能 combobox を生成)。変更箇所は `synology/build_spk.py`
と `synology/app/queue_lib.py` の定数。

| 項目 | 仮置き値 |
|---|---|
| パッケージ名 | `nasne-rescue` |
| 表示名 | `nasne 録画吸い出し機` (確定) |
| Web UI ポート | `28580` |
| 共有フォルダ | 固定なし。wizard で選択/新規作成 |
| DSM アプリ ID | `com.markun.nasne-rescue` (確定) |
| バージョン | `0.1.0-0001` |
| maintainer | `markun` |

- INFO: `dsmuidir="ui"`、`dsmappname`、`adminprotocol/port/url`、
  `startable="yes"`、`thirdparty="yes"`、`checksum` (package.tgz の
  md5、ビルド時に付与)。
- INFO の `arch` は汎用名 (`armv7` 等) ではなく、汎用ツールチェーン
  のプラットフォーム列挙が正 (spksrc の `TC_ARCH`)。
  armv7-7.1: `alpine alpine4k armada370 armada375 armada38x armadaxp monaco`。
  aarch64-7.1: `rtd1296 rtd1619b armada37xx`。
  x64-7.1: `apollolake avoton ... v1000nk` (22 種)。
- `conf/privilege`: `{"defaults":{"run-as":"package"}}`。
- `conf/resource`: data-share (名前は `{{wizard_share_name}}` の
  wizard 変数置換、`rw: ["sc-<pkg>"]`) と port-config
  (`protocol-file: "ui/<pkg>.sc"`)。data-share は起動時に共有
  フォルダを作成し権限を付け、アンインストール後も削除しない。
  7.0-41201 以降 `/var/packages/<pkg>/shares/<名前>` に symlink が
  張られるため、保存先パスを固定で参照できる。
- `ui/config`: URL 型アプリ登録
  (`{".url":{<app-id>:{title, desc, icon:"images/<pkg>-{0}.png",
  type:"url", protocol, port, url, allUsers, grantPrivilege}}}`)。
  アイコンはビルド時に生成する (16–256 の 9 サイズ)。
- wizard (`install_uifile`): 保存先共有フォルダ名、Web UI
  パスワード (空欄可)、nasne アドレス (空欄で自動発見)。
  回答は環境変数 `wizard_*` として postinst に渡る。
  資格情報 (証明書・秘密鍵) は wizard では受け取らず、差し替え・
  削除のしやすい Web UI 登録に寄せる。

## 4. プロセス構成とファイルキュー

```
マネージャ (常駐) ──spawn──> ワーカー (ジョブごと)
                              └─spawn──> rescue.py fetch
                                           └─spawn──> pydtcpip stream
```

- マネージャ (`app/manager.py`、標準ライブラリのみ、Python 3.8+):
  Web UI + JSON API、キュー監視、ワーカー起動・回収・キャンセル、
  起動時復旧、録画一覧取得 (`rescue.py list` 子プロセス、結果は
  `var/listing.json` にキャッシュ)。同梱 Python が無い骨格版でも
  DSM 同梱インタプリタで起動し、エンジン未同梱を画面に表示する。
- ワーカー (`app/worker.py`): `rescue.py fetch --id <content_id>` を
  子プロセスで実行。進捗は保存先の `.<ファイル名>.partial` の
  サイズを 2 秒周期でポーリングしてジョブ JSON に反映する
  (rescue.py 自体は転送中の進捗を標準出力に出さないため)。
  ファイル名規則は rescue.py の `sanitize_id` / `sanitize_title` /
  `recording_filename` を複製しており、同期が必要。
  標準出力/エラーは `var/logs/job-<id>.log` に追記し、末尾を
  ジョブ JSON の `log_tail` に保持する。完了時は `OK:` / `skip` 行
  から結果 (ファイル名・サイズ・SHA-256) を抽出する。
- キュー (`app/queue_lib.py`): `var/queue/{queued,running,done,failed}/`
  にジョブ JSON を置き、状態遷移は rename。JSON 更新は
  一時ファイル + fsync + rename のアトミック書き込み。
  壊れた JSON はエラーとして表面化し、上書き・削除しない。
- 起動時復旧: `running/` に残ったジョブは、確定済み
  (done/failed/cancelled) なら rename のみ、中断なら再キュー
  (試行 3 回まで、超えたら failed)。rescue.py は manifest で
  取得済みをスキップするため再実行は安全。
- キャンセル: マネージャがワーカーのプロセスグループへ SIGTERM。
  ワーカーは rescue.py 子プロセスへ転送し、ジョブを cancelled と
  して `failed/` へ移す (記録は残る)。ジョブ削除は記録のみを消し、
  救出済みファイルには触らない。
- 同時実行数は設定 `concurrency` (既定 1、1–4)。nasne 側の
  セッション・帯域を考えると逐次が無難なため既定は 1。

## 5. Web UI と認証・資格情報

- 内蔵 HTTP (`http.server`) + 単一ファイル UI (`app/ui.html`)。
  DSM デスクトップアイコンは URL 型登録で出す。Web Station 等の
  追加パッケージには依存しない。
- 認証は自前: PBKDF2-HMAC-SHA256 (20 万回) のハッシュを
  `var/auth.json` (0600) に保存。wizard でパスワードを設定した
  場合は postinst がハッシュ化して保存し、空欄の場合は初回
  アクセス時に Web UI で設定する (設定後は再設定不可)。
  セッションは HttpOnly + SameSite=Strict cookie、変更系 API は
  カスタムヘッダ必須。
- 資格情報登録: 証明書・秘密鍵 (hex) を Web UI で受け取り、
  空白除去と hex 形式検証の上で `var/credentials.env` に 0600 で
  アトミック書き込みする。桁数だけを `var/credentials.meta.json`
  に記録し、画面には有無・桁数・登録日時だけを表示する。
  マネージャ/ワーカーは資格情報ファイルを読まず、パスだけを
  rescue.py へ渡す (docs/50 の分担を維持)。子プロセス環境からは
  `PYDTCPIP_*` を除去し、出所を当該ファイルだけに限定する。
- 設定 (`var/config.json`): 共有フォルダ名、ポート、nasne
  アドレス、同時実行数、変換 (`--fix`) 既定、転送タイムアウト。
  ポート変更はパッケージ再起動後に反映。

## 6. 同梱 Python とビルド

- `synology/build_spk.py`: アプリ・rescue ツール・UI 登録・
  アイコン・同梱 Python ツリー・wheel・pydtcpip を組み立てて
  `.spk` を作る。Python ツリーが無ければ骨格版を作り、不足物を
  明示する (`--strict` で失敗扱い)。wheel は zip として
  site-packages へ展開する (console script はビルド時 shebang を
  持つため使わず、`bin/pydtcpip` ラッパーが
  `python -m pydtcpip` を呼ぶ)。Python ツリーからは
  `test` / `idlelib` / `tkinter` / `turtledemo` / `ensurepip` /
  `share/wheelhouse` / `__pycache__` を除く。
  `THIRD_PARTY_NOTICES.txt` に pydtcpip のライセンス文を含める
  (MIT、同梱・再配布可、表記同梱が条件)。
- `synology/build_python_tree.sh`: spksrc を clone し、
  `spk/python314` と `synology/spksrc-recipe/` (wheelhouse レシピ:
  ネイティブ wheel は crossenv、純 Python wheel はそのまま) を
  Docker 内で `arch-<arch>-7.1` ビルドし、抽出して組み立てる。
  レシピは flexget の構成 (Rust 1.88 以上、binutils 2.30 overlay、
  `cross/openssl3`、cryptography 用 CFLAGS、`OPENSSL_*_DIR`) に
  倣う。依存バージョンは pydtcpip v1.0.3 の uv.lock に固定。
- アーキテクチャ別パッケージが必須 (armv7 第一対象、aarch64 / x64
  も同じ手順)。`arch="noarch"` で全アーキテクチャ分を 1 個に
  入れる方式はサイズが膨らむため採らない。

## 7. ローカル検証 (実機なし)

`synology/tests/` のダミーエンジン (`NASNE_RESCUE_RESCUE_CMD`
テストフックで rescue.py を差し替え) による単体・統合テスト
13 件が合格:

- キュー: アトミック書き込み、壊れた JSON の非上書き・表面化、
  設定検証、認証ハッシュ、状態遷移、partial ファイル名規則。
- 統合: 初回パスワード設定・再設定拒否・ログイン、資格情報登録
  (0600、桁数のみ返却、値の非表示、不正 hex で既存を壊さない)、
  一覧取得、ジョブ追加→完了 (結果抽出・進捗 100%)、失敗ジョブ、
  再実行、記録削除で救出ファイルが残ること、実行中ジョブの
  進捗反映とキャンセル、設定保存。
- 復旧: 中断ジョブの再キューと試行上限での failed 化。
- 骨格 .spk: INFO 必須項目、scripts/conf/wizard の同梱、
  package.tgz の中身。

実機 nasne へは接続していない。救出の実機テストも未実施。

## 8. クロスビルド結果 (armv7-7.1、2026-12-14 実測)

開発環境 (x86_64、4 コア) の Docker で spksrc 公式イメージ
(`ghcr.io/synocommunity/spksrc`) を使い、`arch-armv7-7.1` で実行した。

- `spk/python314`: 13 分 04 秒で成功。生成 `.spk` は 30,986,240 バイト。
  抽出した Python ツリーは展開時 72 MB (`bin/python3.14` は
  ARM EABI5 hard-float、`lib/libssl.so.3` 等の依存ライブラリ同梱)。
- 依存 wheelhouse (`spksrc-recipe/`): 3 回の失敗を経て成功。
  1. cryptography: `OPENSSL_LIB_DIR` を自パッケージの staging に
     向けると libssl が無く openssl-sys が失敗する。OpenSSL は
     python314 側 staging にビルドされており (meta staging 再利用)、
     `OPENSSL_STAGING_INSTALL_PREFIX` で指すのが正解だった。
  2. propcache 0.5.4: spksrc crossenv の Cython 3.0.12 では
     `cpython/dict/PyDict_GetItemRef.pxd` が無く失敗する。
     homeassistant が python314 向けに使う 0.5.2 に固定した
     (aiohttp / yarl の要求 `propcache>=0.2.0` は満たす)。
     uv.lock の 0.5.4 との差異はこの 1 点のみ。
  3. `WHEELS_OFFLINE=1` では純 Python wheel を sdist から crossenv
     内でビルドするため、pdm バックエンドの annotated-doc が
     失敗する。offline を外し、純 wheel は PyPI から取得して
     同梱する形にした (プラットフォーム非依存 wheel)。
  成功時の wheelhouse `.spk` は 5,642,240 バイト。ネイティブ
  wheel 8 件 (aiohttp / cffi / cryptography / frozenlist /
  multidict / propcache / pydantic_core / yarl、いずれも
  cp314 linux_armv7l) と純 wheel 25 件の計 33 件。
- 完全版 `.spk` (`build_spk.py --strict`): 27,873,280 バイト
  (26.6 MiB)、`package.tgz` 内 5,601 エントリ。資格情報ファイルは
  含まれないことを確認した。
- バイナリ検証: `python3.14` と cryptography / pydantic_core の
  `.so` は ARM EABI5 hard-float。要求 glibc は最大 2.25
  (cryptography) で、DSM 7.1 の glibc 2.26 に収まる。
- 注意点: 同梱バイナリの RPATH はビルド時の prefix
  (`/var/packages/python314/target/lib` 等) を指しており、本
  パッケージの配置先とは一致しない。そのため全入口
  (`scripts/common.sh`、マネージャの子プロセス環境、ワーカーの
  子プロセス環境、`bin/pydtcpip` ラッパー) で `LD_LIBRARY_PATH`
  に同梱 `python/lib` を設定して解決する。

- 実機投入時の不具合と修正 (2026-12-14): DS216j (DSM 7.2.2) の
  手動インストールで「プラットフォームではサポートされていません」
  となった。原因は `build_spk.py` を直接実行した再ビルドで INFO の
  `arch` が汎用名 `armv7` のまま出力されたこと (プラットフォーム
  列挙への変換は `build_python_tree.sh` 側にしか無かった)。変換を
  `build_spk.py` の `INFO_ARCH` に移して単一の正とし、`--arch` は
  汎用名のみ受け付ける。armv7 の列挙は spksrc
  `toolchain/syno-armv7-7.1/Makefile` の `TC_ARCH` と一致を確認:
  `alpine alpine4k armada370 armada375 armada38x armadaxp monaco`
  (DS216j の Armada 385 は armada38x)。修正後の完全版 `.spk` は
  27,811,840 バイト (26.5 MiB)、SHA-256
  `0dd34179e3787cbd35760d1d09170a008a03d0a3146797b0ef2f0c6a2e24d464`、
  `package.tgz` 内 5,574 エントリ、テスト 13 件合格。

## 9. 未確定事項

- 実機 DSM でのインストール〜常駐〜一覧〜救出の一連確認
  (data-share の wizard 置換、symlink 経路、アイコン表示、
  自動開始、ファイアウォール .sc の効き方)。
- 識別子類 (パッケージ名・表示名・ポート・共有フォルダ名・
  アプリ ID) の確定。
- aarch64 / x64 版のビルドとサイズ。
- 既存共有フォルダを使う場合の案内 (管理者が `sc-<pkg>` に
  読み書きを許可する手作業が要る。wizard で既存名を指定すれば
  data-share worker が権限を付ける想定だが未検証)。
- アップグレード時の var 保持と wizard 再表示の挙動。
- 長期: Dart 製 DTCP コアのネイティブバイナリ化で Python 同梱を
  無くす選択肢 (救出経路への適合確認が前提)。

## 10. v0.5.2: homes サブフォルダ空欄とアンインストール残留の修正 (2026-12-14)

実機 (DS216j) で確認された2件の原因と修正。

### homes 初期値でサブフォルダが空になる

- 症状: ユーザーホームサービス有効化後の再インストールで、wizard の
  保存先共有フォルダ初期値は `homes` になったが、サブフォルダ欄が空で
  保存先が `/volume2/homes` 直下になった。
- 原因の確定: wizard 説明文には「初期値は homes/markun」と表示されて
  いた。説明文とサブフォルダ初期値は同じ `home_user` 変数
  (`SYNOPKG_USERNAME` + `/volume*/homes/<ユーザー名>` の存在確認) から
  生成されるため、ユーザー名取得と homes 検出は成功していた。
  空だったのは textfield の `defaultValue` が DSM の wizard 描画で
  欄に反映されなかったためで、空の回答がそのまま
  `var/config.json` に保存されていた。combobox 側の初期値 `homes` は
  反映されていた。
- 修正 (多層):
  1. wizard: homes 初期値の場合はサブフォルダを必須
     (`allowBlank: false`) にし、空欄のまま進めない形にした。
     `emptyText` にもユーザー名を入れた。
  2. `postinst.py`: 保存先が `homes` でサブフォルダが空なら
     `SYNOPKG_USERNAME` で補完する。ユーザー名が取れない場合は
     homes 直下を保存先にせず、新規フォルダ `nasne-rescue` へ
     フォールバックする (data-share の権限付与先と食い違う場合は
     Web UI 設定で選び直すまで「見つかりません/書き込めません」
     表示になり、homes 直下へ書くことはない)。
  3. アップグレード時も、保存済み設定が homes+空サブフォルダなら
     同じ補完で修復する。

### アンインストール後も設定・資格情報・ログが残る

- 症状: アンインストール wizard の文言は「キュー・設定・登録済み
  資格情報は削除されます」だが、再インストール後も設定・資格情報
  (登録日時そのまま)・ログが全部残っていた。
- 原因の確定: `postuninst` が「DSM が var を消す」前提の no-op だった。
  DSM 7 はパッケージ var (`@appdata/<pkg>`) をアンインストール後も
  保持する仕様で、削除はパッケージ側の仕事 (SynoCommunity の
  installer も `postuninst` で PKGVAR を空にする)。アップグレードは
  アンインストール/インストールの連続で `postuninst` も走るため、
  無条件削除はアップグレードで設定・資格情報を消す事故になる。
- 修正: `postuninst` で `SYNOPKG_PKG_STATUS` が `UNINSTALL` の場合のみ
  var の中身 (キュー・設定・資格情報・ログ) を削除する。`UPGRADE` や
  未設定では一切消さない。削除対象は var 配下のみで、保存先共有
  フォルダと救出済みファイルには触れない。var 内の symlink は
  リンク自体だけを消し、リンク先は辿らない。アンインストール
  wizard の文言にログも明記した。

### テスト

- 追加8件 (homes 補完/フォールバック/明示サブフォルダ維持/
  アップグレード修復/非homes不変、postuninst の
  UNINSTALL削除・UPGRADE保持・未設定保持、共有フォルダ側ファイルと
  symlink 先の保全)。全31件合格 (skip 1)。
- wizard 生成は homes あり/なし両方をシミュレーション確認
  (homes 時: 共有フォルダ初期値 homes、サブフォルダ初期値ユーザー名、
  必須。なし時: nasne-rescue 初期値、サブフォルダ空欄可)。

### 実機確認ポイント

- homes 有効環境で再インストールし、サブフォルダ欄にユーザー名が
  入るか (入らなくても必須化で空のまま進めず、postinst 補完で
  homes/<ユーザー名> になること)。
- アンインストール後に再インストールし、設定・資格情報・ログが
  初期状態に戻っていること。
- アップグレード (上書きインストール) で設定・資格情報・キューが
  保持されること。


## 11. v0.5.3: アンインストール削除の二重化 (2026-12-15)

v0.5.2 を DS216j でアンインストール→再インストールしても
設定・資格情報・ログが残った。v0.5.2 の削除は postuninst のみで、
`find "${PKG_VAR}/" -mindepth 1 -delete` に依存していた。
postuninst 時点では `/var/packages/<pkg>/var` の symlink や
`SYNOPKG_PKGVAR` が既に消えている可能性があり、また
`find -delete` / `-mindepth` は BusyBox のビルド構成依存で、
失敗は `2>/dev/null || true` に隠れていた。

修正: 削除ロジックを `common.sh` の `delete_var_contents` に
集約し、var が確実に存在する preuninst を主、postuninst を
冪等な安全網として両方から呼ぶ。symlink は実体
(`@appdata/<pkg>`) へ解決し、実体が見つからなければ
`/volume*/@appdata/<pkg>` を走査する。削除は素の `rm -rf`
(ドットファイル含む)。`SYNOPKG_PKG_STATUS=UNINSTALL` の
時だけ消し、アップグレードでは一切消さない点は維持。
削除実行は `SYNOPKG_TEMP_LOGFILE` に記録する。
テストは preuninst 削除・アップグレード保持・symlink 経由
削除を追加して34件合格。実機確認待ち。
