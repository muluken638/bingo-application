# Manual deposits: setup and test checklist

## Setup with a new database
1. Stop the server. Unzip over the project root, then `pip install -r requirements.txt`.
2. In `.env` set `DATABASE_URL=sqlite+aiosqlite:///bingo2.db` and copy the new settings
   from `.env.example`. Set `DEPOSIT_INSTRUCTIONS`, `WELCOME_POINTS`, `ADMIN_PASSWORD`
   and optionally `REVIEWERS`.
3. `python -m pytest`, then `python -m app.main`. The tables are created at startup
   (`schema.sql` is a reference copy; you don't need to run it).
4. Every user sends `/start` again and shares their phone number.

## Manual test
- [ ] `/deposit`, finish with a photo: a ticket ID arrives and the balance is unchanged.
- [ ] `/admin`: the ticket is listed and "View" opens the proof.
- [ ] Approve with a different amount: confirm prompt, verified amount credited, user notified.
- [ ] Reject another with a reason: user gets the reason, balance unchanged.
- [ ] Reuse a transaction number (also with spaces or lowercase): refused.
- [ ] Approve the same ticket from two tabs: the second says "Already approved".
- [ ] A reviewer login sees only deposits.

## Reviewing
- Check the reference in Telebirr's own history. Never approve from the screenshot alone.
- Check the recipient is your account, and that payer and amount match. Someone else's
  reference can be submitted first.

## Fixing mistakes
A reference stays used after rejection, and the ledger cannot be edited. Correct a wrong
credit with a new `ADJUSTMENT` entry through `post_entry`, never by editing `wallets`:

    async with Session.begin() as s:
        await post_entry(s, user_id, -50, "ADJUSTMENT", "fix:deposit:7")
