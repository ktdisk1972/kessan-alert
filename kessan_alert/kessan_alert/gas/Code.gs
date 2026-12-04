/**
 * 決算スクリーニング通知：Googleフォーム＋スプレッドシート側のプログラム
 *
 * 1) setup を1回実行 → 記録用のフォームとスプレッドシートができる
 * 2) 「デプロイ」→「新しいデプロイ」→ 種類「ウェブアプリ」
 *      次のユーザーとして実行：自分／アクセスできるユーザー：全員 → デプロイ
 * 3) 表示されたウェブアプリのURLと、setup のログに出る「合言葉」を Python 側の設定に書く
 */

const TZ = 'Asia/Tokyo';

function setup() {
  const props = PropertiesService.getScriptProperties();
  if (props.getProperty('SS_ID')) {
    Logger.log('すでに作成済みです。情報を表示します。');
    showInfo();
    return;
  }
  const ss = SpreadsheetApp.create('株の記録（決算スクリーニング）');
  const form = FormApp.create('株の売買記録');
  form.setDescription('買った・売ったを記録します。日付が空欄なら送信した日になります。');
  form.addMultipleChoiceItem().setTitle('区分').setChoiceValues(['買い', '売り']).setRequired(true);
  form.addTextItem().setTitle('銘柄コード').setRequired(true)
    .setValidation(FormApp.createTextValidation()
      .requireTextMatchesPattern('^[0-9]{3}[0-9A-Za-z]$')
      .setHelpText('4けたの銘柄コード（例：7203）').build());
  form.addTextItem().setTitle('株価（1株あたり）')
    .setValidation(FormApp.createTextValidation().requireNumber().setHelpText('数字で入力').build());
  form.addTextItem().setTitle('株数')
    .setValidation(FormApp.createTextValidation().requireWholeNumber().setHelpText('整数で入力').build());
  form.addDateItem().setTitle('日付（空欄なら今日）');
  form.addParagraphTextItem().setTitle('メモ');
  form.setDestination(FormApp.DestinationType.SPREADSHEET, ss.getId());

  // フォームの回答シートを「記録」に、最初のシートを「監視中」にする
  SpreadsheetApp.flush();
  Utilities.sleep(3000);
  const book = SpreadsheetApp.openById(ss.getId());
  let first = null;
  book.getSheets().forEach(function (s) {
    if (s.getFormUrl()) s.setName('記録');
    else if (!first) first = s;
  });
  if (first) first.setName('監視中');
  ['保有中', '通知履歴', '_state'].forEach(function (n) { if (!book.getSheetByName(n)) book.insertSheet(n); });
  book.getSheetByName('_state').hideSheet();
  book.getSheetByName('通知履歴').appendRow(['日付', '種類', 'コード', '銘柄', '内容']);

  // 銘柄コードと区分が入った「記録用リンク」のひな形
  const items = form.getItems();
  const resp = form.createResponse()
    .withItemResponse(items[0].asMultipleChoiceItem().createResponse('買い'))
    .withItemResponse(items[1].asTextItem().createResponse('9999'));
  props.setProperties({
    SS_ID: ss.getId(),
    FORM_ID: form.getId(),
    SECRET: Utilities.getUuid().replace(/-/g, ''),
    PREFILL: resp.toPrefilledUrl()
  });
  showInfo();
}

function showInfo() {
  const p = PropertiesService.getScriptProperties();
  const form = FormApp.openById(p.getProperty('FORM_ID'));
  Logger.log('フォーム（スマホのホーム画面に追加すると便利）：' + form.getPublishedUrl());
  Logger.log('スプレッドシート：' + SpreadsheetApp.openById(p.getProperty('SS_ID')).getUrl());
  Logger.log('合言葉（Python側の gas_secret に書く）：' + p.getProperty('SECRET'));
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function fmt_(v) {
  if (v instanceof Date) return Utilities.formatDate(v, TZ, 'yyyy-MM-dd HH:mm:ss');
  return v;
}

/** Python から：記録と保存済みの状態を読む */
function doGet(e) {
  const p = PropertiesService.getScriptProperties();
  if (!e || !e.parameter || e.parameter.secret !== p.getProperty('SECRET')) return json_({ ok: false, error: '合言葉が違います' });
  const book = SpreadsheetApp.openById(p.getProperty('SS_ID'));
  const rec = book.getSheetByName('記録');
  const records = rec ? rec.getDataRange().getValues().map(function (r) { return r.map(fmt_); }) : [];
  const st = book.getSheetByName('_state');
  let state = '';
  if (st.getLastRow() > 0) state = st.getRange(1, 1, st.getLastRow(), 1).getValues().map(function (r) { return r[0]; }).join('');
  const form = FormApp.openById(p.getProperty('FORM_ID'));
  return json_({ ok: true, records: records, state: state, prefill: p.getProperty('PREFILL'),
                 form_url: form.getPublishedUrl(), sheet_url: book.getUrl() });
}

/** Python から：状態の保存・一覧の書き込み・メール送信 */
function doPost(e) {
  const p = PropertiesService.getScriptProperties();
  const data = JSON.parse(e.postData.contents);
  if (data.secret !== p.getProperty('SECRET')) return json_({ ok: false, error: '合言葉が違います' });
  const book = SpreadsheetApp.openById(p.getProperty('SS_ID'));

  if (typeof data.state === 'string') {
    const st = book.getSheetByName('_state');
    st.clear();
    const chunks = [];
    for (let i = 0; i < data.state.length; i += 40000) chunks.push([data.state.substring(i, i + 40000)]);
    if (chunks.length) st.getRange(1, 1, chunks.length, 1).setNumberFormat('@').setValues(chunks);
  }
  [['監視中', data.watch], ['保有中', data.holdings]].forEach(function (x) {
    if (!x[1]) return;
    const sh = book.getSheetByName(x[0]);
    sh.clear();
    if (x[1].length) {
      sh.getRange(1, 1, x[1].length, x[1][0].length).setValues(x[1]);
      sh.setFrozenRows(1);
    }
  });
  if (data.logs && data.logs.length) {
    const sh = book.getSheetByName('通知履歴');
    sh.getRange(sh.getLastRow() + 1, 1, data.logs.length, data.logs[0].length).setValues(data.logs);
  }
  if (data.mail) {
    MailApp.sendEmail(Session.getEffectiveUser().getEmail(), data.mail.subject, data.mail.body);
  }
  return json_({ ok: true });
}
