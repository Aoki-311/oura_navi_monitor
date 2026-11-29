# Monitor の CSV ファイル保管

総覧と個人分析の CSV は、作成時点のデータ版・期間・条件を固定して作成する。Firestore のジョブには作成者、有効期限、対象スナップショット、件数、オブジェクト名、世代番号、バイト数が入る。ファイル本体は専用の非公開 Cloud Storage バケットに保存する。総覧、個人分析、News のCSVでは氏名・メール・分析用の利用者番号・個人につけたラベルを出力しない。個人CSVのファイル名にも利用者番号を含めない。News は署名済み管理者リクエストへの直接ダウンロードを使う。

Web の `MONITOR_EXPORT_BUCKET` に、運用で用意した専用バケット名を設定する。社員やブラウザへのバケットアクセス権付与は不要。Web の実行主体にはそのバケットの `exports/v1/` を対象にオブジェクトの作成・取得・削除を許可する。エンドポイントは所有者と期限を確認した後に、保存した世代番号を指定して配信する。URL は Monitor 内でのみ有効。ファイル名の開始日と終了日はどちらも集計対象の日付（日本時間）。

再ダウンロードの有効期限は作成後 1 時間。空結果のファイルは既存の列見出しを保ち、抽出件数、集計期間とデータ反映時点をファイル名・画面で確認できる。個々の CSV の削除及び期限切れジョブの掃除では対応世代のオブジェクトを削除する。通信切断などでメタデータに登録されなかったファイルには、バケットのライフサイクルによる削除を設定する（対象接頭辞 `exports/v1/`、作成後 1 日）。実際の回収時刻は GCS のライフサイクル処理とバケットの保持・復元設定に従う。一般公開権限、他目的との共用、長期保持ポリシーを付けない専用バケットでリリース前に確認する。

## 初回リリースの CSV 確認

通常の候補ビルドで 0% の候補タグを用意し、管理者が同じ集計期間の総覧・個人分析・News の CSV をブラウザで保存する。正式 URL でも対象期間と公開済みデータを確認する。公開手順・受付時点・必要な記録は [ソフトウェアリリース手順](MR_ROSTER_RELEASE.md) を参照する。

## 互換 Web による個別の復旧手順

以下は、互換 Web を使った復旧を別途実施する場合の手順。

互換版でも表示中の期間で総覧・個人 CSV を新規作成できる。作成後のリンクは元の期限まで同じ管理者が再利用できる。News は表示中の期間、対象部門、地域と公開時点を引き継いでダウンロードする。

初回に使う互換 Web は稼働中の `6aa7864` のイメージを digest で固定して作成する。従来の画面と分析コードに、現行の IAP 署名検証、所有者・期限の確認を通した二形式のダウンロード、オブジェクトの世代指定読取を組み合わせる。元の `6aa7864` revision はファイル参照を読めない。旧版に戻す際の Web の宛先は `oura-navi-monitor-fb-<Git SHA 先頭7桁>-<Build ID 先頭8桁>` とする。候補と同じコミットから初回専用 Build で作成し、サービスの URL と元のダウンロードリンクを継続使用する。追加のユーザー権限は不要。

対象の候補 Build ID を確認する。候補と同じリポジトリの同じ Git SHA で `deploy/cloudbuild-csv-rollback.yaml` を実行し、置換変数 `_CANDIDATE_BUILD_ID` に候補 Build ID を指定する。この復旧用 Build は成果物を保管する。

初回用 Build が成功してから `python scripts/csv_rollback.py stage --manifest <release.json> --recovery-build-id <初回用 Build ID> --credential-file <指定資格情報> --evidence-dir <検証記録の保存先>` で互換 revision を準備する。初回の候補 SHA、リポジトリ、候補 Build ID、初回用 Build の成果物 digest を読み返し、従来の安定版からタグなし・0% の互換 revision を準備する。同じ入力で再実行できる。この復旧コマンドは実行アカウント、IAP のオーディエンス、許可管理者、Firestore とバケットの設定を照合する。復旧用 Build ID は互換 revision のラベルにも保存する。

実際の切戻しでは、まず変更受付を止め、実行中の資料処理を完了させ、既存のリリースロックとスケジューラをリリース手順で保全する。互換 Web とその時点の公開済み統計・表関数の適合を確認する。Web と刷新 Job の復旧範囲を別々に決定し、Web が戻る場合も候補・正式のリンクを有効期限まで復旧可能にする。以下は本番変更を別途承認した際の Web 向け実行順である。

1. `python scripts/csv_rollback.py target --manifest <release.json> --evidence-dir <検証記録の保存先> --credential-file <指定資格情報>` で実環境の `revision`・`image`・資料処理の停止を再確認する。
2. 出力の revision を `<互換revision>` に指定し、同じプロジェクトと承認された資格情報で `gcloud run services update-traffic oura-navi-monitor --project=lcs-developer-483404 --region=us-central1 --to-revisions=<互換revision>=100` を実行する。同じ更新で `--update-tags=candidate=<互換revision>` を指定し、既存リンクの origin を保つ。
3. `python scripts/csv_rollback.py verify-serving` に手順1と同じ引数を渡す。正式と対象タグの行・digest を確認し、切替前に保存した総覧／個人リンクで実ファイルのバイト数とハッシュが同じことを確認する。以前の個人識別列を含むCSVは、Firestore本文・オブジェクト保存のどちらからも、元スナップショットの対象期間と値を保って識別列を落とす。元ファイルは編集しない。変換後の同一リンクの内容とファイル名が候補・互換Webの両方で一致すること、所有者以外と期限切れの拒否を個別に確認する。未知の形式や破損を検出したときはダウンロードを止めて画面で再作成を案内する。Web 切戻しの完了だけで Job や資料処理の復旧完了とは扱わない。


### ローカルで両方の Web のダウンロードを照合する

localhost の使い捨て Firestore emulator、プロジェクトの Python 開発依存関係、Playwright と Chromium を用意する。シェルに `FIRESTORE_EMULATOR_HOST=127.0.0.1:<port>` と `MONITOR_CHROME_PATH=<Chromium>` を設定し、`python e2e/rehearse_csv_rollback.py --scratch <作業場所> --output <新しい証拠フォルダ> --port <未使用のポート>` を実行する。候補画面から総覧と個人の CSV をダウンロードし、旧ベースに同じ修正を当てた Web に切り替えて、保存した同じリンクを開く。結果は `rollback.json` と CSV 本体に記録される。

1 MiB を超える総覧CSVの保存途中のキャンセルも確認する。同じローカル環境で `python -m e2e.interrupted_export_fixture --summary-file <保存した総覧CSV> --job-info <一時ジョブ情報> --port <未使用ポート>` を起動する。別の端末から `node e2e/interrupted-export-browser.cjs http://127.0.0.1:<ポート> <一時ジョブ情報> <証拠ディレクトリ> <一時ダウンロードディレクトリ>` を実行する。Chromium が途中まで受信したバイト数を観測してキャンセルし、同じURLを開き直して保存したファイルの件数・長さ・SHA-256とファイル名を照合する。

復旧用イメージで両 Web のダウンロードを照合する場合は、事前取得した候補・互換の digest 固定イメージをローカル Docker に用意する。同じコマンドに `--manifest <release.json> --recovery-image <互換イメージ@sha256:…>` を追加する。ツールはローカルの RepoDigest を照合し、各イメージの `/app` を展開してその内容を同じ手順で起動し、両イメージと Git SHA を証拠に記録する。Firestore、GCS、IAP と分析入力は隔離したローカルのデータを使う。実環境の IAM・イメージ起動・入口確認は本番の別工程で行う。
