/**
 * nfl_pinger.gs — trigger the NFL pipeline from OUTSIDE GitHub.
 *
 * WHY THIS EXISTS (2026-11-29)
 * ---------------------------
 * GitHub's `schedule` event is best-effort, and on F6PJoe/betting it is rationed
 * hard. Measured on 29 Nov, in the 13.9 hours after the uniform crons went live:
 *
 *     nfl_line_snapshots.yml   cron asked for ~55 firings -> 1 delivered
 *     nfl_morning_routine.yml  cron asked for ~21 firings -> 0 delivered
 *     nfl_nightly_grading.yml  cron asked for ~13 firings -> 1 delivered
 *
 * All three workflows were `active`, nothing was queued, and the two firings that
 * did arrive were punctual (11:03Z for a :03 cron, 13:14Z for a :11 cron). So the
 * scheduler is not slow any more — it simply drops most firings. The practical
 * result was that Sunday's slate reached 11:27 ET with no morning run at all and
 * its last line snapshot from the previous Friday: 144 bets two days stale, and
 * every one of them about to get a Closing Line written off a 45-hour-old price.
 *
 * Making the cron denser does not help, because the ration appears to be per-repo
 * per-day rather than per-cron-entry: the previous sparse-but-aimed grid delivered
 * ~30 snapshot runs in 22 hours, while the dense uniform cron delivered 1 in 13.9.
 * Asking for more just makes each slot a lottery.
 *
 * `workflow_dispatch` is NOT rationed the way `schedule` is — it fires on request.
 * So the schedule moves out of GitHub and into a Google Apps Script time trigger,
 * which runs on Google's infrastructure, needs no machine of ours to be awake, and
 * costs nothing. The crons stay in the workflows as a free fallback.
 *
 * SETUP (one time)
 * ----------------
 * 1. Create a GitHub fine-grained personal access token:
 *      github.com/settings/personal-access-tokens
 *      Repository access: only F6PJoe/betting
 *      Permissions: Actions = Read and write   (nothing else)
 *      Expiry: set a reminder, a dead token stops the whole pipeline silently
 * 2. script.google.com -> New project -> paste this file in -> name it "NFL Pinger"
 * 3. Project Settings -> Script properties -> add property
 *      GITHUB_TOKEN = <the token>
 *    Keep it here, not in the code: the code is in a public repo.
 * 4. Run installTrigger() once, and approve the permission prompt.
 * 5. Confirm it works: Executions in the left sidebar should show a run every
 *    15 minutes, and github.com/F6PJoe/betting/actions should start showing runs
 *    with the event "workflow_dispatch".
 *
 * WHAT IT DOES NOT DO
 * -------------------
 * It does not decide whether any work is needed — every workflow already answers
 * that for itself, which is what makes pinging blindly safe:
 *   snapshots  the --only-if-kickoff-within 3 guard, evaluated at execution time,
 *              exits free unless a game is close. Credits are controlled by the
 *              guard, never by how often this fires.
 *   morning    nfl_daily_gate.py checks for Projection Log rows stamped today and
 *              exits free if the run already completed. NOTE: this is why the
 *              dispatch below sends no `force` input — force=true bypasses the
 *              gate and would spend the 80-credit props fetch on every ping.
 *   grading    idempotent full lookback, zero API credits.
 */

const REPO = 'F6PJoe/betting';
const REF = 'main';

/** The trigger target. Keep this cheap — it runs ~96 times a day. */
function pingNflPipeline() {
  const tz = 'America/New_York';
  const now = new Date();
  const hour = Number(Utilities.formatDate(now, tz, 'H'));
  const minute = Number(Utilities.formatDate(now, tz, 'm'));

  // ALWAYS. This is the CLV instrument and the whole reason for the 15-minute
  // cadence: closing lines must be captured inside the final hour before
  // kickoff, after the inactive report lands at T-90.
  dispatch_('nfl_line_snapshots.yml');

  // The product run, wanted as early as possible for price quality. Pinged
  // across a band rather than at one instant so a single failed ping cannot
  // cost the day; the gate makes every ping after the first one free.
  if (hour >= 7 && hour < 12) {
    dispatch_('nfl_morning_routine.yml');
  }

  // Hourly is plenty: grading only has work after a game finishes, and an idle
  // pass is two sheet reads.
  if (minute < 15) {
    dispatch_('nfl_nightly_grading.yml');
  }
}

function dispatch_(workflowFile) {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) {
    throw new Error('No GITHUB_TOKEN script property — see SETUP in this file.');
  }

  const res = UrlFetchApp.fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${workflowFile}/dispatches`,
    {
      method: 'post',
      contentType: 'application/json',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      // No inputs: force defaults to false, so the morning gate still applies.
      payload: JSON.stringify({ ref: REF }),
      muteHttpExceptions: true,
    });

  const code = res.getResponseCode();
  if (code === 204) {
    console.log(`${workflowFile} dispatched`);
    return;
  }

  // 401/403 means the token died or lost its Actions permission; 404 usually
  // means the workflow file was renamed. All of them stop the pipeline dead,
  // so they must not be silent.
  console.error(`${workflowFile} -> HTTP ${code}: ${res.getContentText()}`);
  alertOnce_(`NFL pinger failed: ${workflowFile} returned HTTP ${code}.\n\n` +
             `${res.getContentText()}\n\n` +
             `The pipeline is not being triggered. Most likely the GitHub token ` +
             `expired or lost its Actions: Read and write permission.`);
}

/**
 * Email the account owner, at most once every 6 hours.
 *
 * Rate-limited because this is called from a function that runs every 15
 * minutes: an expired token would otherwise send 96 emails a day and blow the
 * consumer MailApp quota. No address is hardcoded — it goes to whoever owns the
 * script.
 */
function alertOnce_(message) {
  const props = PropertiesService.getScriptProperties();
  const last = Number(props.getProperty('LAST_ALERT_MS') || 0);
  const SIX_HOURS = 6 * 60 * 60 * 1000;
  if (Date.now() - last < SIX_HOURS) return;

  try {
    MailApp.sendEmail({
      to: Session.getEffectiveUser().getEmail(),
      subject: 'NFL pinger failing — pipeline not being triggered',
      body: message,
    });
    props.setProperty('LAST_ALERT_MS', String(Date.now()));
  } catch (e) {
    console.error(`could not send alert: ${e}`);
  }
}

/** Run once, by hand, to install the 15-minute trigger. Safe to re-run. */
function installTrigger() {
  ScriptApp.getProjectTriggers()
    .filter((t) => t.getHandlerFunction() === 'pingNflPipeline')
    .forEach((t) => ScriptApp.deleteTrigger(t));

  ScriptApp.newTrigger('pingNflPipeline').timeBased().everyMinutes(15).create();
  console.log('Trigger installed — pingNflPipeline every 15 minutes.');
}

/** Run by hand to check the token works before trusting the trigger. */
function testDispatch() {
  dispatch_('nfl_nightly_grading.yml');   // zero credits, idempotent
  console.log('If that logged "dispatched", check the repo\'s Actions tab.');
}
