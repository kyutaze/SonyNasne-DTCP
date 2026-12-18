# Synology DSM パッケージ (.spk) — nasne 録画吸い出し機

公式 FW の nasne に残っている録画を、Synology NAS 上で DTCP-IP 経由
(コピーを消費しない `stream` 転送) で救出する DSM 7 向けパッケージ。
Docker / Container Manager は不要で、廉価な ARM 機でも動くことを狙う。
救出エンジンは [pydtcpip](https://github.com/tsukumijima/pydtcpip)、
ドライバは [tools/dtcpip-rescue](../tools/dtcpip-rescue/) の `rescue.py`。

## 構成

```
マネージャ (常駐, app/manager.py)
  ├─ Web UI + JSON API (内蔵 HTTP、自前パスワード認証)
  ├─ ファイルキュー管理 (var/queue/{queued,running,done,failed}/*.json)
  └─ ワーカー起動・監視・キャンセル・再起動時復旧
ワーカー (ジョブごと子プロセス, app/worker.py)
  └─ rescue.py fetch を子プロセスで実行し、進捗 JSON を更新
同梱 Python (python/ 以下, package.tgz に同梱)
  └─ CPython 3.14 + pydtcpip + 依存 wheel (アーキテクチャ別)
保存先
  └─ wizard で選んだ共有フォルダ (既存から選択、または新規作成)
```

- 対象: DSM 7.1 以上 (`os_min_ver="7.1-42962"`)。DSM 6 / 7.0 は対象外。
- 権限: `run-as: package` (root 不要)。NAS 再起動時は自動開始。
- 同時実行は既定 1 (設定で 1–4)。
- キューの状態遷移は JSON ファイルの rename で行い、電源断・再起動を
  跨いでもジョブが消えない。中断したジョブは再キューされ、取得済み
  録画は manifest によりスキップされる。
- 資格情報 (証明書・秘密鍵) は Web UI から登録する (credentials.env ファイルの読み込み)。`var/credentials.env`
  に 0600 で保存する。値は再表示せず、有無と桁数だけ表示する。
  マネージャ/ワーカーはファイルパスを渡すだけで、値を読まない。
  SSH やファイル配置は利用者に要求しない。

## 識別子

表示名と DSM アプリ ID は確定。パッケージ名・ポート・バージョンは
仮置き。共有フォルダ名は固定せず、インストール時の wizard で選ぶ
(既存フォルダの選択、または新規名の入力で作成)。変更箇所は
`build_spk.py` と `app/queue_lib.py` の定数。

| 項目 | 仮置き値 |
|---|---|
| パッケージ名 (`package`) | `nasne-rescue` |
| 表示名 (`displayname`) | `nasne 録画吸い出し機` (確定) |
| Web UI ポート | `28580` |
| 共有フォルダ | 固定なし。wizard の初期値は homes/<インストールユーザー> (ホームフォルダが無い場合は新規 `nasne-rescue`)、既存から選択・新規名入力も可 |
| DSM アプリ ID (`dsmappname`) | `com.markun.nasne-rescue` (確定) |
| バージョン | `0.5.4-0015` |
| maintainer | `markun` |

## インストール (利用者手順)

1. パッケージセンター → 設定 → 信頼レベルを「すべての発行者」にする。
2. 手動インストールで対象アーキテクチャの `.spk` をアップロードする
   (未署名パッケージの警告が出る)。
3. wizard で保存先 (初期値はインストールしているユーザーの
   ホームフォルダ `homes/<ユーザー名>`。ホームフォルダが無い
   場合は新規共有フォルダ `nasne-rescue`。既存の共有フォルダ
   から選ぶ、新しい名前を入力して作成する、共有フォルダ内の
   サブフォルダを指定する、のいずれも可)、Web UI パスワード
   (空欄なら初回アクセス時に設定)、nasne アドレス (空欄で
   自動発見) を入力する。
4. DSM デスクトップのアイコン、または `http://<NAS>:28580/` を開き、
   資格情報を登録して録画一覧から救出をキューに追加する。

既存の共有フォルダを選んだ場合、パッケージ用ユーザー
(`sc-nasne-rescue`) への権限付与が自動では効かないことがある。
Web UI の保存先表示が「書き込めません」の場合は、DSM の
コントロールパネル → 共有フォルダ → 対象フォルダ → 編集 →
権限 → システム内部ユーザー → `sc-nasne-rescue` に
読み取り/書き込みを手動で付与する (UI にも同じ案内が出る)。
一覧取得と nasne 自動発見は保存先権限なしでも動作する。

## 使い方

1. **資格情報の登録**: Web UI の「資格情報」で、`credentials.env`
   ファイルを選んで読み込む (直接入力欄はない)。値は保存後に
   再表示されない。資格情報そのものの取得方法は本パッケージの
   範囲外。
2. **録画一覧の取得**: nasne アドレスを空欄にすると SSDP で
   自動発見する。複数台見つかった場合は対象 nasne の選択欄が
   出るので、救出元を選ぶ (選択するとその機体で一覧を再取得
   する)。SSDP が届かない環境ではアドレスを直接入力する。
   一覧は高さ制限付きで内部スクロールする。
3. **キュー追加**: 録画にチェックを入れて「選択した録画を
   キューに追加」。ジョブには救出元の nasne が保持され、
   ワーカーはその機体へ接続する。取得済みの録画は manifest
   によりスキップされる (「取得済みでも再取得する」で強制可)。
   「番組情報を読める TS に変換する」を選ぶと、保存先の
   `fixed/` 配下に変換後の TS も置く。
4. **進捗と予測**: 実行中ジョブは進捗バーに % と転送速度
   (MB/s)、終了予測時刻を表示する。待機中ジョブは前ジョブの
   予測を積算した開始・終了予測を表示する (速度が安定する
   までは予測を出さない)。完了ジョブは進捗バーを出さず、
   サイズと保存ファイル名だけを表示する。
5. **キャンセル・削除・再実行**: 実行中ジョブはキャンセル、
   待機中・完了・失敗ジョブは削除、失敗・キャンセル済みは
   再実行できる。キューは NAS 再起動・電源断を跨いで保持され、
   中断したジョブは再キューされる。

保存先の共有フォルダ名とサブフォルダ、同時実行数 (1–4)、
転送タイムアウト、変換の既定オン/オフは Web UI の「設定」で
変更できる。保存先を
変更した場合は、その共有フォルダへの `sc-nasne-rescue` の
読み書き権限も DSM 側で確認すること。

「設定」のデバッグモード (既定オフ) をオンにすると、保存先
パス・実体パス・書き込み可否、実行ユーザー、資格情報の登録
状況 (桁数・登録日時) 等のデバッグ情報を表示する。設定の下の
「ログ」枠ではマネージャのログ (`var/manager.log`) の末尾を
簡易表示する (ファイルとしてもそのまま残る)。ジョブの追加・
開始・完了・失敗・キャンセル・再試行 (救出元 nasne、変換有無、
所要時間・平均速度を含む)、一覧取得、設定変更等が記録される。
Web ページへのアクセスログは記録されない (デバッグモードでも
同様)。ログは行動ログのみ。

### アップグレード

新しい `.spk` を手動インストールで上書きする。設定・登録済み
資格情報・キューは `var/` に保持され、そのまま引き継がれる。
保存先共有フォルダと救出済みファイルには触れない。

- 0.1.1 以前から更新する場合、実行ユーザーが
  `nasne-rescue` → `sc-nasne-rescue` に変わるため、下記
  「実行ユーザーと var/ の所有者」の吸収手順が働く。
- `conf/privilege` を手動で root に書き換えていた場合、
  アップグレードで元の内容に戻る (本パッケージは root 不要)。

### 実行ユーザーと var/ の所有者

実行ユーザーは `sc-nasne-rescue` で固定であり、今後変更しない
(`conf/privilege` の `username`)。キュー・設定・資格情報は
このユーザー所有で `var/` (実体は
`/volumeX/@appdata/nasne-rescue`、`/var/packages/nasne-rescue/var`
は symlink) に置かれるため、ユーザー名を変えると既存ファイルが
旧ユーザー所有のまま取り残される (0.1.1 以前は `nasne-rescue`
で動作しており、0.1.3 への更新時にこの問題で起動に失敗した)。

万一ユーザー名変更を伴う移行が必要になった場合の吸収手順:

1. マネージャはログ・PID ファイルを書ける場所へフォールバック
   して起動を優先する (起動失敗にはならない)。
2. Web UI のバナーが、実体パスを指定した所有者修正コマンドを
   案内する。SSH で実行してパッケージを再起動すれば、設定・
   資格情報をそのまま引き継げる:

   ```bash
   sudo chown -R sc-nasne-rescue:sc-nasne-rescue /volumeX/@appdata/nasne-rescue
   sudo synopkg restart nasne-rescue
   ```

   `chown -R` を symlink パス (`/var/packages/nasne-rescue/var`)
   に向けても中身は辿られないため、必ず実体パスを指定する。
3. chown しない場合も、読めないファイルは削除されず
   `*.unreadable-*` として退避保存され、再登録で復旧できる。

### アンインストール

アンインストール時の wizard で、パッケージデータ
(キュー・設定・登録済み資格情報・ログ) を削除するか
保持するか選べる。初期選択は「削除する」で、保持を
選ぶと再インストール時に設定・資格情報・キューが
そのまま引き継がれる。wizard を経由しないアンインストール
(`synopkg` コマンド等) では削除される。
保存先共有フォルダと救出済みファイルは、どちらを
選んでも削除されない。アップグレード時は常に保持される。

## 既知の制限・未検証項目

- 実機検証済みは DS216j (armv7、DSM 7.2.2) のみ。DSM 7.1 /
  7.3 / 7.4 での動作は未検証 (対象は 7.1 以上、7 系できる限り)。
- aarch64 / x64 版もビルド済み (v0.1.5、救出エンジン complete、
  INFO arch 列挙確認) だが、実機検証は未実施。
- nasne と NAS は同一 LAN が前提 (DTCP-IP の AKE に RTT
  局所性チェックがあるため、VPN 越し等では救出できない。
  一覧取得の手動アドレス指定は SSDP が届かない経路向け)。
- 救出はコピーを消費しない `stream` 転送。ムーブ (ダビング)
  ではないため、nasne 側の録画と残コピー数は減らない。
- 資格情報 (証明書・秘密鍵) は別途用意が必要。取得方法は
  本パッケージの範囲外。
- Web UI は HTTP (平文) で、自前パスワード認証のみ。
  LAN 内での利用を前提とし、インターネットへ公開しないこと。
- BS/CS 録画、Buffalo 製 nasne 互換機での救出は未検証。
- NAS 再起動後の自動開始、中断ジョブの復旧、同時実行数 2
  以上、DSM デスクトップアイコン、ファイアウォール定義
  (.sc) の実挙動は未検証。
- 未署名パッケージのため、信頼レベル「すべての発行者」と
  手動インストールが必要。

## ビルド

### 骨格パッケージ (エンジンなし)

```bash
python3 synology/build_spk.py --arch armv7 --out /tmp/nasne-rescue.spk
```

同梱 Python が無い骨格版でもマネージャと Web UI は DSM 同梱
インタプリタで起動し、エンジン未同梱であることを画面に表示する。
不足物はビルド時に明示される (`--strict` で失敗扱いにできる)。

### 完全版 (同梱 Python + 依存 wheel + pydtcpip)

SynoCommunity spksrc でアーキテクチャ別にクロスビルドする。
Docker とネットワークが必要で、初回は数十分かかる。

```bash
# pydtcpip のチェックアウトを用意した上で
synology/build_python_tree.sh armv7 ./build-spksrc /path/to/pydtcpip
# -> synology/dist/nasne-rescue-armv7.spk
```

内部では spksrc の `spk/python314` (CPython 3.14) と、
`spksrc-recipe/` の wheelhouse レシピ (aiohttp / cryptography /
pydantic-core 等のネイティブ wheel を crossenv でクロスビルドし、
純 Python wheel と合わせる) を `arch-armv7-7.1` でビルドし、
抽出した Python ツリーへ wheel と pydtcpip を配置して
`build_spk.py` で組み立てる。

アーキテクチャは `armv7` / `aarch64` / `x64` に対応する
(INFO の `arch` は各汎用ツールチェーンのプラットフォーム列挙)。
PyPI の既製 wheel は glibc 要件 (cryptography は manylinux_2_31) が
DSM 7.1 の glibc 2.26 に合わないため、依存はクロスビルドが本線。

## テスト

```bash
python3 -m unittest discover -s synology/tests -v
```

ダミーエンジン (`tests/dummy_rescue.py`) でマネージャ/キュー/
ワーカー/認証/資格情報登録/キャンセル/再起動復旧と、骨格 .spk の
組み立てを検証する。実機 nasne へは接続しない。

## ディレクトリ

```
synology/
  README.md              このファイル
  app/
    manager.py           常駐マネージャ (Web UI + キュー管理)
    worker.py            ジョブ実行ワーカー
    queue_lib.py         ファイルキュー・設定・認証の共通部
    ui.html              Web UI (単一ファイル)
    postinst.py          wizard 回答の取り込み
    hash_password.py     wizard パスワードのハッシュ化
  spk/
    INFO.template        パッケージメタデータ雛形
    conf/                privilege / resource (data-share, port-config)
    scripts/             preinst/postinst/start-stop-status 等
    WIZARD_UIFILES/      インストール/アンインストール wizard
    ui/                  DSM デスクトップ登録 (config, .sc, icons 生成)
  spksrc-recipe/         依存 wheelhouse の spksrc レシピ
  build_spk.py           .spk 組み立て
  build_python_tree.sh   spksrc クロスビルド + 組み立て
  tests/                 単体・統合テストとダミーエンジン
```
