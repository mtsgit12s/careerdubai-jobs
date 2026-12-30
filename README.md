# CareerDubai daily job import

Every three hours (often later than planned, GitHub decides the exact time), GitHub runs `import_jobs.py`. It reads employers' own public job feeds, keeps the quality Dubai roles and saves the list to `jobs.json` and each full description to `details/<slug>.json`. The /jobs page reads the list, and each /jobs/<slug> page reads its own details file. 

## Two standing rules
1. **Closed jobs go.** Every run opens every listed job on the employer's own site and removes it if it is closed. If the site can't be reached, the job stays and is checked again at the next run. Nothing else removes a listed job: not its age, not a limit.
2. **Fewer than 10 new jobs in a day means more employers.** The next day, the importer checks the employers in `watchlist.json` and moves any with a suitable Dubai job into `sources.json`.

`history.json` records new jobs, removed jobs (with the reason) and added employers for each day.

## Set up (once)
1. On github.com, create a **public** repository named `careerdubai-jobs`.
2. Choose **Add file > Upload files** and upload `import_jobs.py`, `sources.json`, `jobs.json` and `README.md`.
3. Choose **Add file > Create new file**, name it `.github/workflows/daily.yml`, paste in the contents of `daily.yml` and commit.
4. Open **Actions > Daily job import > Run workflow** once. A green tick means it works.
5. In `remixer-prompt.txt`, replace `YOUR-GITHUB-USERNAME`, then paste the text into the Remixer chat for careerdubai.com. Check the preview before you publish.

## What counts as quality
- Dubai, senior or skilled roles; no internships, junior, assistant, temporary or part-time roles
- Any age, as long as the employer still has it open
- Hotel and restaurant roles start at director or general manager level
- If a monthly salary is published, it must reach AED 20,000
- No recruitment agencies, and no ads that ask candidates to pay
- At most 30 roles per employer (never removes a job already listed)

Change these at the top of `import_jobs.py`.

## Add an employer
Only add employers' own careers sites, never a recruitment agency. Put a square logo in `logos/` and add a line to `sources.json`. It works for employers whose careers pages run on Greenhouse, Lever, Ashby, SmartRecruiters, Teamtailor, Recruitee, Oracle, SAP SuccessFactors or Workday (add only a few Workday sites at a time, it limits fast callers); `id` is the company name in the careers page address.

If a feed is briefly down, that employer's roles stay and are checked again at the next run. If most feeds fail, the file is left unchanged and GitHub marks the run as failed.
