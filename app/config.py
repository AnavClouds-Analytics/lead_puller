"""Every setting lives in .env. Each value is read fresh from the environment when it is used, so changing
.env and running `docker compose up -d` is all it takes. Nothing here needs a code change."""
import os

APP_VERSION = "2.9.0"

# (name, default, type, group, what it does). Order = order on the Settings page and in .env.example.
SETTINGS = [
    ("APP_PASSWORD", "", "secret", "Login", "Password for the tool"),
    ("SESSION_DAYS", "30", "int", "Login", "Days before you have to log in again"),
    ("COOKIE_SECURE", "1", "bool", "Login", "1 once the site is on HTTPS (it should be); 0 only for local testing"),

    ("SEAMLESS_API_KEY", "", "secret", "Keys", "Optional. Seamless keys are normally added on the Accounts page; "
                                               "a key here shows up there as one more account"),
    ("ANTHROPIC_API_KEY", "", "secret", "Keys", "Optional. Only for the \"Describe it\" box (console.anthropic.com → API Keys)"),
    ("CLAUDE_MODEL", "claude-sonnet-5-5", "str", "Keys", "Claude model used by the \"Describe it\" box"),

    ("SPENDING_ENABLED", "1", "bool", "Spending", "0 = master switch: nothing is searched or researched"),
    ("MONTHLY_CREDIT_BUDGET", "9500", "int", "Spending", "Max credits per calendar month, all accounts together (0 = no limit)"),
    ("ACCOUNT_RESERVE", "50", "int", "Spending", "Never take an account's balance below this; the next account is used instead"),
    ("LOW_BALANCE_WARNING", "500", "int", "Spending", "Warning banner when an account's balance is below this (0 = off)"),
    ("DEFAULT_TARGET", "1000", "int", "Spending", "Emails pre-filled in \"Contacts with email\" on a new pull"),
    ("DEFAULT_MAX_CREDITS_PER_EMAIL", "1.3", "float", "Spending",
     "Max credits pre-filled on a new pull = target × this (you can change it per pull)"),

    ("REQUIRE_COMPANY_WEBSITE", "1", "bool", "Saving credits",
     "Skip people whose company has no website before paying (no website = almost never a work email)"),
    ("SKIP_NO_EMAIL_SERVER", "1", "bool", "Saving credits",
     "Skip companies whose domain can't receive email (free DNS check) before paying"),
    ("MAX_PER_COMPANY", "3", "int", "Saving credits", "Default max people per company in one pull (0 = no limit)"),
    ("UPDATED_WITHIN_MONTHS", "12", "int", "Saving credits",
     "Default for new pulls: only contacts Seamless updated in the last N months (fresher = more emails; 0 = any)"),
    ("SLICE_BY_COMPANY_SIZE", "1", "bool", "Saving credits",
     "Split each search by company size and track every slice, so expensive slices are left for later"),
    ("MOVE_ON_SEARCH_COST", "1.0", "float", "Saving credits",
     "Move to the next slice when finding each new email costs more than this many search credits"),
    ("MOVE_ON_PAGES", "3", "int", "Saving credits", "…measured over this many search pages"),
    ("FRESH_RESCAN", "1", "bool", "Saving credits",
     "When a search has been fully scanned, later runs ask Seamless only for people updated since then"),
    ("BANK_DAYS", "14", "int", "Saving credits",
     "People found but not needed (target reached) are kept and used first by the next pull with the same "
     "filters, for this many days"),
    ("SYNC_SEAMLESS_SAVED", "1", "bool", "Saving credits",
     "Add everyone already researched in your Seamless accounts (website, Chrome extension) to the "
     "already-pulled memory, so they're never paid for again (free)"),
    ("SAVED_SYNC_HOURS", "24", "int", "Saving credits", "How often to re-read your Seamless saved contacts"),
    ("SAVED_LOOKBACK_DAYS", "730", "int", "Saving credits", "How far back to read saved contacts the first time"),
    ("SAVED_MAX_PAGES", "60", "int", "Saving credits", "Max pages of 500 saved contacts read per sync"),
    ("FIRST_BATCH", "25", "int", "Saving credits",
     "The first research batch of every pull is this small; the email rate is checked before sending more"),
    ("PAUSE_BELOW_EMAIL_RATE", "30", "int", "Saving credits",
     "If fewer than this % of that first batch have an email, the pull pauses and asks before spending more (0 = off)"),
    ("EXPECTED_EMAIL_RATE", "80", "int", "Saving credits",
     "% of researched people expected to have an email, until your own history says otherwise"),

    ("SEAMLESS_EMAIL_ONLY", "1", "bool", "Seamless charges",
     "2.8.3: every Seamless lookup asks for the email only (1 credit a person), never the phone (5 more), whatever "
     "each Seamless user's Contact Data setting says"),
    ("SEAMLESS_PRICE_CHECK", "1", "bool", "Seamless charges",
     "Read Seamless's real balance right before and after every lookup, to see what it really charged (free)"),
    ("SEAMLESS_MAX_PER_PERSON", "2", "float", "Seamless charges",
     "Pause the pull if Seamless charges more than this many credits a person (email only should be 1)"),
    ("SEAMLESS_TEST_BATCH", "10", "int", "Seamless charges",
     "The first lookup of every pull, on every Seamless account (and after each Resume of a price pause), is only "
     "this many people, so a wrong price costs a few credits, not thousands (0 = off)"),
    ("SEAMLESS_SEARCH_ROWS_PER_CREDIT", "50", "int", "Seamless charges",
     "Seamless charges 1 credit per this many people a search shows (its docs: 1 per 50 results)"),

    ("EMAIL_GUESSING", "1", "bool", "Email guessing",
     "Before paying Seamless for a person, guess their email from their company's known format and check it with "
     "MillionVerifier; only a \"valid\" answer is used, anything else is paid for in Seamless as usual (0 = off)"),
    ("GUESS_PROBE", "0", "bool", "Email guessing",
     "2.2: at a company whose email format isn't known yet, try the common full-name formats (first.last@, "
     "firstlast@, first_last@) with MillionVerifier before paying Seamless to learn it (0 = always pay for the first "
     "person, as in 2.1). 2.8.5: off by default; it cost about 7-11 MillionVerifier checks for every email it found"),
    ("GUESS_PROBE_FORMATS", "3", "int", "Email guessing", "How many of those formats to try for that first person (1-3)"),
    ("GUESS_PROBE_LEARN_MIN", "20", "int", "Email guessing",
     "2.6: once this many companies' formats are known, the common formats are tried in the order that's most often "
     "right at your companies (the same formats are tried, only the order changes)"),
    ("GUESS_PROBE_PEOPLE", "2", "int", "Email guessing",
     "2.6: how many people at one company get the common formats tried before giving up on that company (1-3)"),
    ("GUESS_MAX_COMPANY_SIZE", "5000", "int", "Email guessing",
     "2.2: never guess at companies bigger than this many employees (more people share a name there); 0 = no limit"),
    ("GUESS_MAX_CHECKS_PER_PERSON", "2", "int", "Email guessing",
     "Most MillionVerifier checks for one person before paying Seamless (a 2nd only when the company uses two formats)"),
    ("GUESS_MIN_CHECKS_LEFT", "5000", "int", "Email guessing",
     "Stop guessing (and pay Seamless as usual) when MillionVerifier has fewer checks left than this. 2.8.5: 5000 by "
     "default, so guessing never uses up the checks AnavMail needs for every new lead (same MillionVerifier key)"),
    ("GUESS_STOP_BELOW_RATE", "40", "int", "Email guessing",
     "Stop guessing at a company once fewer than this % of its guesses came back valid (after 3 guesses)"),
    ("GUESS_INITIAL_FORMATS", "0", "bool", "Email guessing",
     "1 = also guess initial formats (jsmith@, j.smith@) when nobody else seen at the company would share the address. "
     "Off by default: another J. Smith there could own it. Formats like john@ are never guessed"),
    ("GUESS_PER_STEP", "10", "int", "Email guessing",
     "Guesses checked per step, so Pause and Stop always answer quickly"),
    ("GUESS_PARALLEL", "10", "int", "Email guessing",
     "2.8: MillionVerifier checks run this many at a time, each at a different company (1 = one at a time, as before). "
     "Same checks and credits, much faster"),
    ("GUESS_TIMEOUT_SECONDS", "10", "int", "Email guessing",
     "MillionVerifier answer time limit per check (2–60); a slow answer counts as not valid, never as valid"),
    ("GUESS_CACHE_DAYS", "30", "int", "Email guessing",
     "Reuse a MillionVerifier answer for the same address for this many days instead of paying for it again"),
    ("GUESS_ERRORS_PAUSE", "3", "int", "Email guessing",
     "After this many MillionVerifier errors in a row, stop guessing for 30 minutes and pay Seamless as usual"),
    ("VERIFIER_REFRESH_MINUTES", "5", "int", "Email guessing",
     "2.8.4: re-read MillionVerifier's real balance (a free call) this often while a pull is guessing. Lead Puller "
     "adds up all of MillionVerifier's credit types and no longer takes the number sent back with each check"),
    ("GUESS_WAIT_FOR_VERIFIER_MINUTES", "30", "int", "Email guessing",
     "2.8.4: when MillionVerifier is paused after errors, a pull waits up to this many minutes for it instead of "
     "paying Seamless for people whose email could have been guessed (0 = don't wait, pay Seamless as before)"),
    ("MILLIONVERIFIER_API_KEY", "", "secret", "Email guessing",
     "Optional. The MillionVerifier key is normally added on the Accounts page; a key here is used when none is set there"),
    ("MILLIONVERIFIER_BASE_URL", "https://api.millionverifier.com/api/v3", "str", "Email guessing",
     "MillionVerifier API address"),

    ("ICYPEAS_ENABLED", "1", "bool", "Icypeas (second source)",
     "2.5: when Seamless has no usable email for a person, ask Icypeas (needs the Icypeas key on the Accounts page; "
     "0 = off, Seamless only)"),
    ("ICYPEAS_SEARCH", "1", "bool", "Icypeas (second source)",
     "On \"People at my companies\" pulls, when Seamless has no more people, search Icypeas's database for the "
     "companies that are still short (same job titles), then look up their emails. 0.02 Icypeas credits per person "
     "the search returns; 1 per email found (0 = off)"),
    ("ICYPEAS_ACCEPT_PROBABLE", "0", "bool", "Icypeas (second source)",
     "1 = also use emails Icypeas rates \"probable\" (up to 5% bounce); 0 (recommended) = only ultra sure / very sure "
     "(under 1% bounce)"),
    ("ICYPEAS_MAX_CREDITS_PER_PULL", "500", "int", "Icypeas (second source)",
     "Most Icypeas credits one pull or enrichment may use (0 = no limit)"),
    ("ICYPEAS_MIN_CREDITS_LEFT", "20", "int", "Icypeas (second source)",
     "Stop asking Icypeas when it has fewer credits left than this (only known when the account email is set)"),
    ("ICYPEAS_BATCH", "100", "int", "Icypeas (second source)",
     "People sent to Icypeas in one lookup (it works in the background; answers are read a few seconds later)"),
    ("ICYPEAS_SEARCH_MAX_PAGES", "10", "int", "Icypeas (second source)",
     "Most pages of 100 people read per batch of companies in the people search"),
    ("ICYPEAS_WAIT_MINUTES", "20", "int", "Icypeas (second source)",
     "A pull waits this long for Icypeas's answers before finishing; later answers still fill in (for LATE_DAYS)"),
    ("ICYPEAS_LATE_DAYS", "3", "int", "Icypeas (second source)",
     "People still waiting for Icypeas when a pull finishes are asked / read later by themselves, for this many days "
     "(0 = never); never for pulls you stopped"),
    ("ICYPEAS_SECONDS_BETWEEN_CALLS", "1.5", "float", "Icypeas (second source)",
     "Wait at least this long between two lookups or searches (Icypeas allows 1 bulk lookup a second; results are read "
     "at most 25 times a minute)"),
    ("ICYPEAS_POLL_SECONDS", "4", "float", "Icypeas (second source)",
     "How often a running Icypeas lookup is checked for answers (free)"),
    ("ICYPEAS_READS_PER_MINUTE", "25", "int", "Icypeas (second source)",
     "Most answer checks per minute (Icypeas allows 30)"),
    ("ICYPEAS_TIMEOUT_SECONDS", "40", "int", "Icypeas (second source)", "Icypeas answer time limit per call"),
    ("ICYPEAS_ERRORS_PAUSE", "3", "int", "Icypeas (second source)",
     "After this many Icypeas errors in a row, stop asking Icypeas for 30 minutes"),
    ("ICYPEAS_API_KEY", "", "secret", "Icypeas (second source)",
     "Optional. The Icypeas key is normally added on the Accounts page; a key here is used when none is set there"),
    ("ICYPEAS_ACCOUNT_EMAIL", "", "str", "Icypeas (second source)",
     "Optional. Your Icypeas login email, only to read the credits left (also settable on the Accounts page)"),
    ("ICYPEAS_BASE_URL", "https://app.icypeas.com/api", "str", "Icypeas (second source)", "Icypeas API address"),

    ("PROSPEO_MAX_CREDITS_PER_PULL", "300", "int", "Prospeo (second source)",
     "2.9: most Prospeo credits one pull or enrichment may use (0 = no limit). The on/off switches for Prospeo and "
     "its company search are on the Accounts page, not here"),
    ("PROSPEO_MIN_CREDITS_LEFT", "20", "int", "Prospeo (second source)",
     "Stop asking Prospeo when it has fewer credits left than this"),
    ("PROSPEO_BATCH", "50", "int", "Prospeo (second source)", "People per email lookup call (Prospeo allows up to 50)"),
    ("PROSPEO_SEARCH_COMPANIES", "50", "int", "Prospeo (second source)",
     "Company lists: companies searched together in one Prospeo people search (up to 500)"),
    ("PROSPEO_SEARCH_MAX_PAGES", "4", "int", "Prospeo (second source)",
     "Pages (25 people each, 1 credit a page) read per group of companies before moving on"),
    ("PROSPEO_SECONDS_BETWEEN_CALLS", "1", "float", "Prospeo (second source)",
     "Pause between Prospeo calls of the same kind (its Starter plan allows 5 lookups and 1 search a second)"),
    ("PROSPEO_TIMEOUT_SECONDS", "40", "int", "Prospeo (second source)", "Prospeo answer time limit per call"),
    ("PROSPEO_ERRORS_PAUSE", "3", "int", "Prospeo (second source)",
     "After this many Prospeo errors in a row, stop asking Prospeo for 30 minutes"),
    ("PROSPEO_API_KEY", "", "secret", "Prospeo (second source)",
     "Optional. The Prospeo key is normally added on the Accounts page; a key here is used when none is set there"),
    ("PROSPEO_BASE_URL", "https://api.prospeo.io", "str", "Prospeo (second source)", "Prospeo API address"),

    ("ENRICH_MAX_ROWS", "5000", "int", "Enrich contacts",
     "2.3: largest file the Enrich contacts page accepts"),
    ("ENRICH_USE_SEAMLESS", "1", "bool", "Enrich contacts",
     "Look people up in Seamless on the Enrich contacts page (1 credit each); 0 = only free checks, guessing and Icypeas"),
    ("ENRICH_DEFAULT_MAX_CREDITS", "1.2", "float", "Enrich contacts",
     "Max Seamless credits pre-filled for an enrichment = rows that need a lookup × this"),

    ("DEFAULT_PER_COMPANY", "2", "int", "Company lists",
     "People per company preselected for \"People at my companies\" pulls (most senior first)"),
    ("COMPANY_LIST_MAX", "2000", "int", "Company lists", "Largest company list one pull accepts"),
    ("COMPANY_SKIP_DAYS", "90", "int", "Company lists",
     "2.5: a new company list leaves out companies already in a pull you made in the last N days (their people are "
     "already pulled; searching them again only costs search credits). \"Run again\" on a pull is not affected (0 = off)"),
    ("COMPANY_BATCH", "100", "int", "Company lists", "Companies per Seamless search (Seamless allows up to 100)"),
    ("RESLICE_FULL_SHARE", "50", "int", "Company lists",
     "Only used when Seamless doesn't say how many people match: when this % of a batch's companies already have "
     "enough people, search the rest again without them"),
    ("RESLICE_SMART", "1", "bool", "Company lists",
     "2.2: leave companies that already have enough people out of the next search as soon as that costs less than it "
     "saves (searching again shows some people a second time, and Seamless charges for those rows again)"),
    ("RESLICE_MAX_TIMES", "8", "int", "Company lists", "Most times one batch of companies is searched again"),
    ("EXTRA_TRIES_PER_COMPANY", "1", "int", "Company lists",
     "2.2: when someone at a company comes back with no email, Lead Puller may pay for up to this many more people "
     "there (so the company still gets its people); 0 = never"),

    ("LOCATION_APPLIES_TO", "contact", "str", "Search",
     "Default \"Location applies to\": contact = person's location (recommended), company, bothOR, bothAND"),
    ("PAGE_SIZE", "50", "int", "Search", "Max people per search page (pages are sized to what's still needed)"),
    ("RESEARCH_BATCH", "100", "int", "Search", "Max people sent for research per call (Seamless max 500)"),
    ("MAX_PULLS_AT_ONCE", "3", "int", "Search",
     "2.8: pulls that run at the same time, all on the same Seamless account (more wait in line). 1 = one at a time"),
    ("POLL_SECONDS", "4", "int", "Search", "Seconds between checks for research results (free)"),
    ("RATE_LIMIT_PER_MIN", "55", "int", "Search", "Calls per minute per endpoint (Seamless allows 60 per organization)"),
    ("RESEARCH_WAIT_MINUTES", "15", "int", "Search", "Wait this long for slow research answers, then finish without them"),
    ("LATE_ANSWER_HOURS", "24", "int", "Search", "Keep checking (free) for answers that arrive late, for this many hours"),
    ("LATE_POLL_MINUTES", "5", "int", "Search", "How often to check for late answers"),
    ("ERROR_PAUSE_AFTER", "5", "int", "Search", "Pause a pull after this many Seamless errors in a row"),
    ("DNS_TIMEOUT_SECONDS", "3", "float", "Search", "Wait this long for the email-server check (a timeout never skips anyone)"),
    ("DNS_CACHE_DAYS", "30", "int", "Search", "Days to remember the email-server check per domain"),

    ("EMAIL_PICK", "best", "str", "Downloads",
     "best = per person the email with the best status, then highest confidence; seamless = Seamless's primary email"),
    ("DEFAULT_COLUMNS", "email,first_name,last_name,company", "str", "Downloads",
     "Columns of the \"Download for AnavMail\" file, in order"),
    ("TABLE_PAGE_SIZE", "50", "int", "Downloads", "Rows per page in tables"),

    ("IMPORT_OLD_DATABASE", "1", "bool", "Advanced",
     "On the first start, copy everyone already paid for, the do-not-pull list and the Seamless accounts from the old "
     "Lead Puller database (leadpuller.db in DATA_DIR), so nobody is paid for again"),
    ("SEAMLESS_BASE_URL", "https://api.seamless.ai/api/client/v1", "str", "Advanced", "Seamless API address"),
    ("DATA_DIR", "./data", "str", "Advanced", "Folder for the database (docker-compose sets /data)"),
]

_TYPES = {k: t for k, _, t, _, _ in SETTINGS}
_DEFAULTS = {k: d for k, d, _, _, _ in SETTINGS}


def _load_dotenv(path):
    """Plain KEY=value lines; # comments; quotes optional. Never overrides a variable already set."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if v and v[0] in "\"'":
                    q = v[0]
                    v = v[1:v.index(q, 1)] if q in v[1:] else v[1:]
                elif " #" in v:
                    v = v.split(" #", 1)[0].strip()
                if k and k not in os.environ:
                    os.environ[k] = v
    except FileNotFoundError:
        pass


_load_dotenv(os.environ.get("ENV_FILE", ".env"))


def _raw(name):
    v = os.environ.get(name)
    return _DEFAULTS.get(name, "") if v is None or v.strip() == "" and _DEFAULTS.get(name, "") else (v or "").strip()


class _Cfg:
    def __getattr__(self, name):
        if name not in _TYPES:
            raise AttributeError(name)
        raw, t = _raw(name), _TYPES[name]
        if t == "int":
            try:
                return int(float(raw))
            except ValueError:
                return int(float(_DEFAULTS[name]))
        if t == "float":
            try:
                return float(raw)
            except ValueError:
                return float(_DEFAULTS[name])
        if t == "bool":
            return raw.lower() in ("1", "true", "yes", "on")
        return raw


cfg = _Cfg()


def _mask(v):
    return ("•••• " + v[-4:]) if v else ""


def shown_settings():
    """For the read-only Settings page: every setting, its current value (secrets masked) and what it does."""
    groups = {}
    for k, _, t, g, help_ in SETTINGS:
        v = _raw(k)
        groups.setdefault(g, []).append({"key": k, "value": _mask(v) if t == "secret" else v, "help": help_})
    return [{"group": g, "rows": rows} for g, rows in groups.items()]
