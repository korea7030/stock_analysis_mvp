# SEC filing tool frontend

Standalone static Next.js application for `https://app.finnblog.pe.kr`.

The dashboard implementation remains in `../frontend/components/SecFilingDashboard.tsx`. This app owns only the tool-domain layout, metadata, robots policy, runtime API configuration, and static export.

## Environment

- `NEXT_PUBLIC_SITE_URL`: publication origin, default `https://finnblog.pe.kr`.
- `NEXT_PUBLIC_TOOL_URL`: tool origin, default `https://app.finnblog.pe.kr`.
- `NEXT_PUBLIC_API_BASE_URL`: optional build-time API override. `public/config.json` remains the runtime fallback.

Both site URL values must be HTTP(S) origins without a path, query, hash, or credentials, and they must be different.

## Earnings calendar

The dashboard opts in with `GET /calendar?weeks=1&kind=earnings&include_filings=true`.
If Nasdaq dates are unavailable and there are no earnings rows, related SEC
8-K Item 2.02 filings can appear as `status=filed` with a filing date
(`event_date`) and EDGAR link (`source_url`), not an earnings announcement date.
This is a partial set, not a forecast feed. Incomplete responses are not cached
as full weeks. For missing dates, the backend can reuse daily Nasdaq results
for up to six hours in the same server process. A confirmed empty day replaces
its snapshot. The dashboard retains previously shown releases for dates in
`X-Earnings-Failed-Dates` unless a newer row for the same ticker is available.
Incomplete or failed requests retry after successive delays of 30, 60 and
120 seconds, then offer manual retry. A complete empty schedule clears the
display and does not trigger an SEC search.

## Economic calendar

The standalone dashboard requests `GET /calendar?kind=economic&weeks=1&weekly_feed=true`
from the configured backend. This mode returns the full Korean-week USD schedule
from Forex Factory, without the combined calendar's item cap. Other queries
retain the existing API behavior. Invalid mode combinations return 400; a missing
weekly feed returns 503, not an empty calendar. The existing Worker snapshot
can render first or act as a fallback. Importance filters run locally.

The backend caches the weekly feed for one hour. It checks registered official
reports after their scheduled release in background tasks. A document can be
`reported` with an `actual_source_url` and no numeric `actual`. Unknown indicators
remain visible; missing forecasts and actuals are not inferred. While the tool
is open, it refreshes every five minutes and makes one earlier check after
15 seconds for `verification_pending` results. This does not require a new scheduler.

## Commands

Run tool commands from the repository root so npm installs both frontend workspaces and shared imports resolve through the root `node_modules` directory:

```bash
npm ci
npm run lint:tool
npm run build:tool
```

The static deployment output is `out`. It contains the tool root, 404 page, and `robots.txt`; it must not contain AdSense code or editorial routes.

## Cloudflare Workers

Create the tool project with root directory `tool-frontend`, build command `npm ci --prefix .. && npm run build`, deploy command `npm run deploy`, and custom domain `app.finnblog.pe.kr`. The parent-prefix install prepares the repository-root npm workspace so shared imports from `frontend` resolve. `wrangler.jsonc` deploys `out` as Workers Static Assets. Pin `NODE_VERSION=22.16.0` and configure all environment variables above. Full deployment and legacy redirect settings are documented in `../DEPLOYMENT_CHECKLIST.md`.
