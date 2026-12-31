export const meta = {
  name: 'review-loop',
  description: "Bjorn's reviews before the first push (AGENTS.md, Checks): checks, Claude's code-review and a fresh Fable pass, each finding run and tiered, Blockers and Majors fixed and committed locally, the fix's diff reviewed again, three rounds at most. Pushes nothing; Astra's round is run.py's.",
  whenToUse: 'On a branch ready for its first push, or after a push to review what it adds. args: {base?: "origin/main", rounds?: 3}',
  phases: [
    { title: 'Checks', detail: 'ruff, lint, typecheck and the tests of what changed' },
    { title: 'Review', detail: "code-review at high effort and a fresh Fable 5.2 pass" },
    { title: 'Verify', detail: 'each new finding run, then given a tier and an origin' },
    { title: 'Fix', detail: 'Blockers, Majors and small Minors that turn no new corner, a failing test first, committed locally' },
  ],
}

const BASE = (args && args.base) || 'origin/main'
const ROUNDS = Math.min((args && args.rounds) || 3, 3) // AGENTS.md: three rounds at most

const FINDINGS = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          file: { type: 'string' },
          line: { type: 'integer' },
          summary: { type: 'string', description: 'the defect, one sentence' },
          scenario: { type: 'string', description: 'concrete inputs or state, and what goes wrong' },
        },
        required: ['file', 'line', 'summary', 'scenario'],
      },
    },
  },
  required: ['findings'],
}

const REPORT = {
  type: 'object',
  properties: { ...FINDINGS.properties, skill_report: { type: 'boolean', description: 'false when the text says the code-review skill gave no report' } },
  required: ['findings', 'skill_report'],
}

const VERDICTS = {
  type: 'object',
  properties: {
    verdicts: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          index: { type: 'integer', description: 'the finding number given in the prompt' },
          real: { type: 'boolean', description: 'shown by running it (a failing test or a script), not by reading' },
          evidence: { type: 'string', description: 'what was run and what it printed, or why it is wrong' },
          tier: { type: 'string', enum: ['Blocker', 'Major', 'Minor', 'Note', 'none'] },
          origin: { type: 'string', enum: ['change', 'fix', 'main', 'none'] },
          small_fix: { type: 'boolean', description: 'for a Minor: the fix is small, stays where the finding is, adds no loop, retry or stored state' },
          new_corner: { type: 'boolean', description: 'AGENTS.md, Checks, a new corner is left: in code the change does not touch, about behaviour the change is not for, or its fix needs a new loop, retry, stored state, contract change or file' },
          test: { type: 'string', description: 'for a Blocker or Major: the test, type or lint rule that catches it from now on, or why nothing can' },
        },
        required: ['index', 'real', 'evidence', 'tier', 'origin', 'small_fix', 'new_corner'],
      },
    },
  },
  required: ['verdicts'],
}

const SHA = { type: 'object', properties: { sha: { type: 'string' } }, required: ['sha'] }
const CHECKS = {
  type: 'object',
  properties: { green: { type: 'boolean' }, failures: { type: 'string' } },
  required: ['green', 'failures'],
}
const FIXED = {
  type: 'object',
  properties: {
    fixed: { type: 'array', items: { type: 'object', properties: { index: { type: 'integer' }, commit: { type: 'string' } }, required: ['index', 'commit'] } },
    not_fixed: { type: 'array', items: { type: 'object', properties: { index: { type: 'integer' }, why: { type: 'string' } }, required: ['index', 'why'] } },
  },
  required: ['fixed', 'not_fixed'],
}

// An agent that was skipped or died gives null: the loop stops there and returns what it has.
const head = () => agent('Run `git rev-parse HEAD` in the repository and return its output as sha. Change nothing.',
  { label: 'head', schema: SHA, model: 'haiku', effort: 'low' }).then(r => (r ? r.sha.trim() : null))

const key = f => `${f.file}:${f.summary.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim().slice(0, 80)}`

const ledger = []
const seen = new Set()
let since = BASE // round 1 reviews the branch; a later round the fixes' commits alone
let fixHeavy = 0
let unreviewed = [] // fix commits no review has seen yet
const noSkill = [] // rounds, with their range, whose code-review agent got no report from the skill
// AGENTS.md, Checks: a Blocker or a Major from main that turns a new corner gets a pull request
// of its own, not a fix on this branch.
const ownPr = r => r.origin === 'main' && r.new_corner && (r.tier === 'Blocker' || r.tier === 'Major')
// What a fixed new corner's row adds: its proper design is still an issue to file.
const cornerNote = r => r.new_corner ? ' (the smallest fix of a new corner: file its proper design with tools/codereview/file_issue.py)' : ''
// What became of a row that the fix step did not fix, whether the loop goes on or stops.
const settled = (r, stopped) =>
  r.unverified ? 'unverified: no verdict'
    : !r.real ? 'wrong'
    : stopped && r.toFix ? `not fixed: the loop stopped (${stopped})`
    : r.toFix ? 'not fixed: the fix step did not say'
    : r.tier === 'none' ? 'real, with no tier: give it one'
    : ownPr(r) ? 'from main, a new corner: not fixed on this branch, it needs a pull request of its own'
    : r.tier === 'Note' && r.origin !== 'main' ? 'a Note: no issue'
    : `${r.new_corner ? 'a new corner: ' : ''}to become an issue: file it with tools/codereview/file_issue.py (the loop files none)`
const result = more => ({
  ...(more || {}),
  ...(noSkill.length && { no_skill_review: `${noSkill.join(', ')}: the code-review skill gave no report, only its agent's own reading, if it gave one: run the skill in the session` }),
  ledger,
  unreviewed_fixes: unreviewed,
})
const stop = (why, more) => result({ stopped: why, ...(more || {}) })

for (let round = 1; round <= ROUNDS; round++) {
  const span = since === BASE ? `the branch against ${BASE} (\`git diff ${BASE}...HEAD\`)` : `what the last round's fixes added (\`git diff ${since}..HEAD\`)`
  log(`Round ${round}: ${span}`)
  const start = await head()
  if (!start) return stop('no commit read: the head step gave nothing')

  phase('Checks')
  const checks = await agent(
    `In this repository, run the checks of AGENTS.md (Checks) that bear on ${span}: \`uv run ruff check packages tests tools recipes\`, \`pnpm lint\`, \`pnpm typecheck\`, and the vitest and pytest files of the changed areas (SKIP_NATS_TESTS=1 when the bus is not up; the Blender and Nuke tests only where VFX_BLENDER or VFX_NUKE is set). Judge the committed tree: ignore untracked files, and first run \`git status --porcelain --untracked-files=no\`: any line it prints is a tracked file changed and not committed, which the reviews and the fix step would take for the branch, so then green is false and failures says which files. Change nothing. green is true only if every command passed; failures has each failing command and its first lines of output.`,
    { label: `checks:${round}`, phase: 'Checks', schema: CHECKS, effort: 'low' })
  if (!checks) return stop('the checks step gave nothing')
  if (!checks.green) {
    log(`Round ${round}: checks fail; the review waits for them`)
    return stop('checks fail', { failures: checks.failures })
  }

  phase('Review')
  // This agent has no schema: the skill's fork inherits its caller's tools, and given
  // StructuredOutput it puts its findings there and reports nothing. The next one copies them out.
  const [text, fable] = await parallel([
    () => agent(
      `Review ${span} for correctness bugs with the code-review skill at high effort (invoke the Skill tool: skill "code-review", args "high ${since === BASE ? BASE + '...HEAD' : since + '..HEAD'}"). Report every finding it gives, each with file, line, a one-sentence summary and a concrete failure scenario. Say first whether the skill gave its report (an empty list is one). If it could not be run, or ended without a report ("No report is included"), say so, review the change yourself and report your own findings. Change no file.`,
      { label: `code-review:${round}`, phase: 'Review' }),
    () => agent(
      `You review a change to this repository and know nothing else of it. Read tools/codereview/codereview_v2.md: it is your brief, but unlike its reader you can read any file of the checkout and run read-only commands. The change: ${span}. Find every correctness bug you can trace, each with file, line, a one-sentence summary and a concrete failure scenario. Change no file.`,
      { label: `fable:${round}`, phase: 'Review', schema: FINDINGS, model: 'fable', effort: 'high', agentType: 'general-purpose' }),
  ])
  const own = text && await agent(
    `Copy the review below into the fields asked for: every finding, in its own words, none added, dropped or judged. Run nothing.\n\n${text}`,
    { label: `findings:${round}`, phase: 'Review', schema: REPORT, model: 'haiku', effort: 'low' })
  if (own && !own.skill_report) {
    noSkill.push(`round ${round} (${since === BASE ? `${BASE}...` : `${since}..`}${start})`)
    log(`Round ${round}: the code-review skill gave no report`)
  }
  // AGENTS.md wants both: one that gave nothing is no clean round.
  const found = [own, fable].filter(Boolean).flatMap(r => r.findings)
  // One finding both reviewers gave is one row.
  const fresh = found.filter((f, i) => !seen.has(key(f)) && found.findIndex(g => key(g) === key(f)) === i)
  // A stop before the verify step keeps what was found, as rows no one has run.
  const halt = (why, more) => {
    fresh.forEach(f => ledger.push({ round, ...f, outcome: `unverified: the loop stopped (${why})` }))
    return stop(why, more)
  }
  if (!own || !fable) return halt(`${own ? 'the Fable pass' : fable ? 'code-review' : 'neither review'} gave nothing: the round is not done`, !own && text ? { code_review_text: text } : {})
  unreviewed = []
  // A finding with a row is settled: a repeat is said on its row, never a second row. A repeat of
  // one fixed means that fix may not hold, so the loop stops there instead of ending clean.
  const again = ledger.filter(r => found.some(f => key(f) === key(r)))
  again.forEach(r => { r.outcome += ` (reported again in round ${round})` })
  fresh.forEach(f => seen.add(key(f)))
  log(`Round ${round}: ${found.length} findings, ${fresh.length} not seen before`)
  if (again.some(r => r.outcome.startsWith('fixed in'))) {
    return halt('a finding marked fixed was reported again: check that its fix holds')
  }
  if (!fresh.length) break

  phase('Verify')
  const list = fresh.map((f, i) => `${i + 1}. ${f.file}:${f.line}: ${f.summary}\n   ${f.scenario}`).join('\n')
  const v = await agent(
    `Check each finding below on this checkout by running it: a failing test or a short script, never by reading alone (AGENTS.md, Checks: on PR #1 half of what three models reported was wrong). Write what you run in a folder outside the checkout (the system's temporary folder), not in the repository, leave the checkout as you found it, and give the path in the evidence. Then give each real one its tier and origin by AGENTS.md's definitions (Blocker, Major, Minor, Note; origin: the change as first pushed, a fix of an earlier round, or main). Round ${round}; ${round === 1 ? `a commit after ${BASE} that fixed a finding of an earlier review (its message says so) is a "fix" too` : `the fixes of earlier rounds are the commits after ${since}`}. Say of each whether it turns a new corner (AGENTS.md, Checks: in code the change does not touch, about behaviour the change is not for, or a fix that needs a new loop, retry, stored state, contract change or file). Return one verdict per finding, by its number.\n\n${list}`,
    { label: `verify:${round}`, phase: 'Verify', schema: VERDICTS, effort: 'high' })
  if (!v) {
    fresh.forEach(r => ledger.push({ round, ...r, outcome: 'unverified: the verify step gave nothing' }))
    return stop('the verify step gave nothing: these findings are unverified, not wrong')
  }
  const verdicts = new Map(v.verdicts.map(x => [x.index, x]))
  const rows = fresh.map((f, i) => ({ round, ...f, ...(verdicts.get(i + 1) || { unverified: true, real: false, evidence: 'no verdict', tier: 'none', origin: 'none', small_fix: false, new_corner: false }) }))
  // Seen means settled (AGENTS.md: a finding with a row is not written again), but for one with
  // no verdict, which is judged again when reported again.
  rows.filter(r => r.unverified).forEach(r => seen.delete(key(r)))
  const real = rows.filter(r => r.real && r.tier !== 'none')
  const toFix = real.filter(r => ((r.tier === 'Blocker' || r.tier === 'Major') && !ownPr(r)) || (r.tier === 'Minor' && r.small_fix && !r.new_corner))
  toFix.forEach(r => { r.toFix = true })
  const big = real.filter(r => r.tier === 'Blocker' || r.tier === 'Major')
  const missing = rows.filter(r => r.unverified).length
  log(`Round ${round}: ${real.length} real (${big.length} Blocker or Major), ${toFix.length} to fix${missing ? `, ${missing} with no verdict` : ''}`)

  // AGENTS.md: two rounds running with most findings in the fix of the round before, stop.
  fixHeavy = real.length && real.filter(r => r.origin === 'fix').length * 2 > real.length ? fixHeavy + 1 : 0
  if (fixHeavy >= 2) {
    rows.forEach(r => ledger.push({ ...r, outcome: settled(r, 'two rounds running found mostly their fixes') }))
    return stop('two rounds running found mostly the fixes of the round before: make that corner simpler')
  }

  let fixedBy = new Map()
  let notFixed = new Map()
  let fx = null
  if (toFix.length) {
    phase('Fix')
    const work = toFix.map((r, i) => `${i + 1}. [${r.tier}${r.new_corner ? ', a new corner' : ''}] ${r.file}:${r.line}: ${r.summary}\n   ${r.scenario}\n   shown by: ${r.evidence}`).join('\n')
    fx = await agent(
      `Fix each finding below on this branch, a failing test in the repository first (the verify step's scripts are outside the checkout; use them as a guide). Keep each fix where its finding is: no new loop, retry or stored state for a Minor. A finding marked a new corner gets only the smallest fix that closes the hole (refuse or guard, not redesign): its proper design is left to an issue. Run the checks of what you touched. Commit each fix locally with a plain descriptive sentence as its message and the repository's attribution line; push nothing. Return the commit of each fix by its number, and what you did not fix and why.\n\n${work}`,
      { label: `fix:${round}`, phase: 'Fix', schema: FIXED })
    if (fx) {
      fixedBy = new Map(fx.fixed.filter(x => toFix[x.index - 1]).map(x => [toFix[x.index - 1], x.commit]))
      notFixed = new Map(fx.not_fixed.filter(x => toFix[x.index - 1]).map(x => [toFix[x.index - 1], x.why]))
    }
  }
  // The branch says what was committed, not the fix step's answer, which may be missing. One
  // read decides what is unreviewed, whichever step gave nothing: a range no review has seen,
  // up to HEAD when no head could be read.
  const end = toFix.length ? await head() : start
  unreviewed = end === start ? [] : [`${start}..${end || 'HEAD'}`]
  const lost = !toFix.length ? '' : !fx ? 'the fix step gave nothing' : !end ? 'no commit read after the fix step' : ''
  if (lost) {
    rows.forEach(r => ledger.push({ ...r, outcome: fixedBy.get(r)
      ? `fixed in ${fixedBy.get(r)}, not confirmed (${lost})${cornerNote(r)}` : settled(r, lost) }))
    return stop(`${lost}: check the branch for its commits`)
  }
  if (end === start) fixedBy = new Map()
  rows.forEach(r => ledger.push({ ...r, outcome:
    fixedBy.get(r) ? `fixed in ${fixedBy.get(r)}${cornerNote(r)}` : notFixed.get(r) ? `not fixed: ${notFixed.get(r)}`
      : r.toFix && end === start ? 'not fixed: no commit on the branch' : settled(r) }))

  // AGENTS.md: a fix made for a review gets this review. (Astra's later round is another rule:
  // only after a fix of a Blocker or a Major.)
  if (!unreviewed.length) break
  since = start
  if (round === ROUNDS) log(`${ROUNDS} round${ROUNDS === 1 ? '' : 's'}: the last round's fixes are unreviewed, and another is the user's to ask for`)
}

return result()
