/**
 * EPT Shared Multi-Person Stock Take Backend (Google Apps Script)
 *
 * Setup (2 minutes):
 * 1. Create a new Google Sheet in your EPT/ Google Drive folder named "Stock Take 2026-27".
 * 2. Open Extensions -> Apps Script, delete any starter code, and paste this entire file.
 * 3. Go to Project Settings (gear icon) -> Script Properties -> Add script property:
 *      Property: STOCK_SYNC_TOKEN
 *      Value:    (a random secret string, e.g. 24+ characters — save the same value in GitHub Secrets)
 * 4. Click Deploy -> New deployment -> Type: Web app:
 *      - Execute as: Me
 *      - Who has access: Anyone
 *    Click Deploy, authorize when prompted, and copy the Web app URL (ends with /exec).
 * 5. Add two GitHub Repository Secrets in electricpowertool/electricpowertool.github.io:
 *      - STOCK_SYNC_URL   = the Web app URL ending in /exec
 *      - STOCK_SYNC_TOKEN = the exact same secret string from step 3
 */

const ACTIVE_SHEET_NAME = 'Active Counts';
const LOG_SHEET_NAME = 'Push Log';

const ACTIVE_HEADERS = [
  'Item Code',
  'Description',
  'Sage Qty',
  'Counted Qty',
  'Variance',
  'Counted By',
  'Counted At',
  'Status',
];

const LOG_HEADERS = [
  'Push Batch',
  'Pushed At',
  'Item Code',
  'Description',
  'Sage Qty Before',
  'Counted Qty',
  'Same-Day Sales',
  'Adjustment Posted',
  'Sage Qty After',
  'Counted By',
  'Sage Movement ID',
  'Result',
];

function getExpectedToken_() {
  const token = PropertiesService.getScriptProperties().getProperty('STOCK_SYNC_TOKEN');
  if (!token) {
    throw new Error('STOCK_SYNC_TOKEN is not set in Script Properties.');
  }
  return token.trim();
}

function jsonOut_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function getOrCreateSheet_(name, headers) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName(name);
  if (!sheet) {
    sheet = ss.insertSheet(name);
  }
  if (sheet.getLastRow() === 0) {
    sheet.appendRow(headers);
    sheet.setFrozenRows(1);
    const headerRange = sheet.getRange(1, 1, 1, headers.length);
    headerRange.setFontWeight('bold');
    headerRange.setBackground('#f3f4f6');
  }
  return sheet;
}

function normalizeCellDate_(rawVal) {
  if (rawVal && typeof rawVal.toISOString === 'function') {
    return rawVal.toISOString();
  }
  return String(rawVal || '').trim();
}

function readAllCounts_(sheet) {
  const lastRow = sheet.getLastRow();
  const counts = {};
  if (lastRow < 2) return counts;

  const values = sheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).getValues();
  for (let i = 0; i < values.length; i++) {
    const code = String(values[i][0] || '').trim();
    if (!code) continue;
    counts[code] = {
      code: code,
      desc: String(values[i][1] || ''),
      baseQty: Number(values[i][2]) || 0,
      qty: Number(values[i][3]) || 0,
      variance: Number(values[i][4]) || 0,
      by: String(values[i][5] || ''),
      countedAt: normalizeCellDate_(values[i][6]),
      status: String(values[i][7] || 'pending'),
    };
  }
  return counts;
}

function readPushLog_(logSheet) {
  const lastRow = logSheet.getLastRow();
  const rows = [];
  if (lastRow < 2) return rows;

  const values = logSheet.getRange(2, 1, lastRow - 1, LOG_HEADERS.length).getValues();
  for (let i = 0; i < values.length; i++) {
    const code = String(values[i][2] || '').trim();
    if (!code) continue;
    const pushedAt = normalizeCellDate_(values[i][1]);
    rows.push({
      batchId: String(values[i][0] || ''),
      pushedAt: pushedAt,
      code: code,
      desc: String(values[i][3] || ''),
      sageBefore: Number(values[i][4]) || 0,
      countedQty: Number(values[i][5]) || 0,
      sameDaySales: Number(values[i][6]) || 0,
      adjustment: Number(values[i][7]) || 0,
      sageAfter: Number(values[i][8]) || 0,
      by: String(values[i][9] || ''),
      movementId: String(values[i][10] || ''),
      result: String(values[i][11] || ''),
    });
  }
  return rows;
}

function readLastPushed_(logSheet) {
  const rows = readPushLog_(logSheet);
  const lastPushed = {};
  for (let i = 0; i < rows.length; i++) {
    const r = rows[i];
    // Skip failed rows so failed pushes don't mark an item as counted/pushed
    if (r.result && r.result.toLowerCase().indexOf('error') !== -1) continue;
    lastPushed[r.code] = {
      pushedAt: r.pushedAt,
      sageBefore: r.sageBefore,
      countedQty: r.countedQty,
      adjustment: r.adjustment,
      sageAfter: r.sageAfter,
      by: r.by,
      result: r.result,
    };
  }
  return lastPushed;
}

function doGet(e) {
  try {
    const token = (e && e.parameter && e.parameter.token) ? String(e.parameter.token).trim() : '';
    if (!token || token !== getExpectedToken_()) {
      return jsonOut_({ ok: false, error: 'Unauthorized' });
    }

    const action = (e && e.parameter && e.parameter.action) ? String(e.parameter.action).trim() : '';
    const sheet = getOrCreateSheet_(ACTIVE_SHEET_NAME, ACTIVE_HEADERS);
    const logSheet = getOrCreateSheet_(LOG_SHEET_NAME, LOG_HEADERS);

    if (action === 'report') {
      return jsonOut_({
        ok: true,
        log: readPushLog_(logSheet),
        counts: readAllCounts_(sheet),
        serverTime: new Date().toISOString(),
      });
    }

    const counts = readAllCounts_(sheet);
    const lastPushed = readLastPushed_(logSheet);

    return jsonOut_({
      ok: true,
      counts: counts,
      lastPushed: lastPushed,
      serverTime: new Date().toISOString(),
    });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(15000);

    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : '{}';
    const body = JSON.parse(raw);
    const token = String(body.token || '').trim();
    if (!token || token !== getExpectedToken_()) {
      return jsonOut_({ ok: false, error: 'Unauthorized' });
    }

    const activeSheet = getOrCreateSheet_(ACTIVE_SHEET_NAME, ACTIVE_HEADERS);
    const logSheet = getOrCreateSheet_(LOG_SHEET_NAME, LOG_HEADERS);
    const action = String(body.action || '');

    if (action === 'upsert') {
      const code = String(body.code || '').trim();
      if (!code) return jsonOut_({ ok: false, error: 'Missing item code' });

      const desc = String(body.desc || '');
      const baseQty = Number(body.baseQty) || 0;
      const qty = Number(body.qty);
      if (isNaN(qty) || qty < 0) return jsonOut_({ ok: false, error: 'Invalid qty' });

      const variance = qty - baseQty;
      const by = String(body.by || '').trim();
      const countedAt = String(body.countedAt || new Date().toISOString());
      const status = 'pending';
      const rowData = [code, desc, baseQty, qty, variance, by, countedAt, status];

      const lastRow = activeSheet.getLastRow();
      let foundRow = -1;
      if (lastRow >= 2) {
        const codes = activeSheet.getRange(2, 1, lastRow - 1, 1).getValues();
        for (let i = 0; i < codes.length; i++) {
          if (String(codes[i][0] || '').trim() === code) {
            foundRow = i + 2;
            break;
          }
        }
      }

      if (foundRow > 0) {
        activeSheet.getRange(foundRow, 1, 1, rowData.length).setValues([rowData]);
      } else {
        activeSheet.appendRow(rowData);
      }

      return jsonOut_({ ok: true, code: code, qty: qty, serverTime: new Date().toISOString() });
    }

    if (action === 'delete') {
      const code = String(body.code || '').trim();
      if (!code) return jsonOut_({ ok: false, error: 'Missing item code' });

      const lastRow = activeSheet.getLastRow();
      if (lastRow >= 2) {
        const allRows = activeSheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).getValues();
        const remaining = allRows.filter(function (row) {
          const c = String(row[0] || '').trim();
          return c && c !== code;
        });
        activeSheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).clearContent();
        if (remaining.length > 0) {
          activeSheet.getRange(2, 1, remaining.length, ACTIVE_HEADERS.length).setValues(remaining);
        }
      }
      return jsonOut_({ ok: true, code: code, serverTime: new Date().toISOString() });
    }

    if (action === 'clear') {
      const lastRow = activeSheet.getLastRow();
      let cleared = 0;
      if (lastRow >= 2) {
        cleared = Object.keys(readAllCounts_(activeSheet)).length;
        activeSheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).clearContent();
      }
      return jsonOut_({ ok: true, cleared: cleared, serverTime: new Date().toISOString() });
    }

    if (action === 'complete_push') {
      const batchId = String(body.batchId || new Date().toISOString());
      const pushedAt = String(body.pushedAt || new Date().toISOString());
      const results = Array.isArray(body.results) ? body.results : [];

      if (results.length > 0) {
        const logRows = results.map(function (r) {
          return [
            batchId,
            pushedAt,
            String(r.code || ''),
            String(r.desc || ''),
            Number(r.sageBefore) || 0,
            Number(r.countedQty) || 0,
            Number(r.sameDaySales) || 0,
            Number(r.adjustment) || 0,
            Number(r.sageAfter) || 0,
            String(r.by || ''),
            String(r.movementId || ''),
            String(r.result || ''),
          ];
        });
        const startRow = logSheet.getLastRow() + 1;
        const neededRows = startRow + logRows.length - 1;
        if (neededRows > logSheet.getMaxRows()) {
          logSheet.insertRowsAfter(logSheet.getMaxRows(), neededRows - logSheet.getMaxRows());
        }
        logSheet.getRange(startRow, 1, logRows.length, LOG_HEADERS.length).setValues(logRows);
      }

      // Clear only pushed codes whose Counted At has not changed since the push started
      // (preserves any new counts or recounts entered during the push, and uses clearContent()
      // so the sheet's maxRows never shrinks or hits "cannot delete all non-frozen rows").
      const clearMap = {};
      for (let i = 0; i < results.length; i++) {
        if (results[i].cleared !== false && results[i].code) {
          clearMap[String(results[i].code).trim()] = String(results[i].countedAt || '').trim();
        }
      }
      const lastRow = activeSheet.getLastRow();
      if (lastRow >= 2) {
        const allRows = activeSheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).getValues();
        const remaining = allRows.filter(function (row) {
          const c = String(row[0] || '').trim();
          if (!c) return false;
          if (!Object.prototype.hasOwnProperty.call(clearMap, c)) return true;
          const pushedCountedAt = clearMap[c];
          if (pushedCountedAt) {
            const currentAt = normalizeCellDate_(row[6]);
            if (currentAt && currentAt !== pushedCountedAt) {
              return true;
            }
          }
          return false;
        });
        activeSheet.getRange(2, 1, lastRow - 1, ACTIVE_HEADERS.length).clearContent();
        if (remaining.length > 0) {
          activeSheet.getRange(2, 1, remaining.length, ACTIVE_HEADERS.length).setValues(remaining);
        }
      }

      return jsonOut_({
        ok: true,
        logged: results.length,
        serverTime: new Date().toISOString(),
      });
    }

    if (action === 'trigger_push') {
      const ghToken = (PropertiesService.getScriptProperties().getProperty('GH_DISPATCH_TOKEN') || '').trim();
      if (!ghToken) {
        return jsonOut_({
          ok: false,
          error: 'GH_DISPATCH_TOKEN is not set in Apps Script Properties yet.',
        });
      }
      const url = 'https://api.github.com/repos/electricpowertool/electricpowertool.github.io/actions/workflows/push-sage.yml/dispatches';
      const resp = UrlFetchApp.fetch(url, {
        method: 'post',
        contentType: 'application/json',
        headers: {
          Authorization: 'Bearer ' + ghToken,
          Accept: 'application/vnd.github+json',
          'X-GitHub-Api-Version': '2022-11-28',
          'User-Agent': 'EPT-Stock-Take-AppsScript',
        },
        payload: JSON.stringify({ ref: 'main' }),
        muteHttpExceptions: true,
      });
      const code = resp.getResponseCode();
      if (code === 204 || code === 200) {
        return jsonOut_({
          ok: true,
          message: 'Push to Sage started',
          serverTime: new Date().toISOString(),
        });
      }
      return jsonOut_({
        ok: false,
        error: 'GitHub dispatch failed (HTTP ' + code + '): ' + resp.getContentText().slice(0, 200),
      });
    }

    return jsonOut_({ ok: false, error: 'Unknown action: ' + action });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.message ? err.message : err) });
  } finally {
    lock.releaseLock();
  }
}

function authorizeExternalRequest() {
  UrlFetchApp.fetch('https://api.github.com', { muteHttpExceptions: true });
}

function dispatchWorkflow_(workflowFile) {
  const ghToken = (PropertiesService.getScriptProperties().getProperty('GH_DISPATCH_TOKEN') || '').trim();
  if (!ghToken) {
    throw new Error('GH_DISPATCH_TOKEN is not set in Apps Script Properties.');
  }
  const url = 'https://api.github.com/repos/electricpowertool/electricpowertool.github.io/actions/workflows/' + workflowFile + '/dispatches';
  const resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + ghToken,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'EPT-Stock-Take-AppsScript',
    },
    payload: JSON.stringify({ ref: 'main' }),
    muteHttpExceptions: true,
  });
  const code = resp.getResponseCode();
  if (code !== 204 && code !== 200) {
    throw new Error('GitHub dispatch failed for ' + workflowFile + ' (HTTP ' + code + '): ' + resp.getContentText().slice(0, 200));
  }
}

/**
 * Reliable daily evening auto-push (set up a daily 7pm-8pm Time-driven trigger in Apps Script -> Triggers).
 * Runs 7 days a week whenever Active Counts has pending items; skips dispatching if Active Counts is empty.
 */
function scheduledPushToSage() {
  const activeSheet = getOrCreateSheet_(ACTIVE_SHEET_NAME, ACTIVE_HEADERS);
  const pendingCount = Object.keys(readAllCounts_(activeSheet)).length;
  if (pendingCount === 0) {
    Logger.log('No pending counts in Active Counts — skipping scheduled Push to Sage.');
    return;
  }
  dispatchWorkflow_('push-sage.yml');
  Logger.log('Dispatched push-sage.yml for ' + pendingCount + ' pending item(s).');
}

/**
 * Optional reliable daily catalogue sync (set up a daily 6pm-7pm Time-driven trigger in Apps Script -> Triggers).
 */
function scheduledSyncFromSage() {
  dispatchWorkflow_('sync-sage.yml');
  Logger.log('Dispatched sync-sage.yml.');
}
