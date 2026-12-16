# Supply & Demand PRO Stock Scanner

TradingView Pine indicator ("Supply Demand PRO | Valid Pattern + Retest") ka Python port.
GitHub Actions par schedule se chalta hai aur NSE stocks scan karta hai.

Scanner ye batata hai:
- **New signals**: pichli `signal_bars` completed candles me BUY / SELL (entry, SL, target)
- **Live trades**: jo trade khule hain (SL / target hit nahi hua)
- **Watchlist**: fresh mature zones jo current price ke `watch_pct`% ke andar hain

## Setup (5 min)
1. GitHub par naya repo banao aur ye saari files upload karo (`.github/workflows/scan.yml` ka folder structure same rehna chahiye).
2. **Settings → Pages → Source = GitHub Actions** select karo (ye ek baar karna hai).
3. **Actions → Stock Scanner → Run workflow** se pehla run karo.
4. Run complete hone par dashboard ka link milta hai: `https://<username>.github.io/<repo>/`. Isse browser ke new tab me khol lo aur bookmark kar lo.
5. Dashboard har 15 min me naye scan ke saath update hota hai (page 5 min me khud refresh hota hai). **Run scan now** button naye tab me Actions page kholta hai.

Dashboard me stock naam par click karne se TradingView chart bhi naye tab me khulta hai.
Report `Summary` me aur `scan-results` artifact (`report.md`, `signals.json`, `index.html`) me bhi milti hai.

Dhyan: GitHub Pages free plan me sirf **public repo** ke liye chalta hai, aur dashboard par signals sabko dikhenge. Private rakhna ho to GitHub Pro/Team chahiye, ya sirf Telegram alerts use karo.

## Telegram alerts (optional)
1. Telegram par `@BotFather` se bot banao, token lo.
2. Bot ko message bhejo, phir `https://api.telegram.org/bot<TOKEN>/getUpdates` kholkar `chat.id` nikalo.
3. Repo → **Settings → Secrets and variables → Actions** me ye 2 secrets add karo:
   `TELEGRAM_BOT_TOKEN` aur `TELEGRAM_CHAT_ID`.

## Settings (`config.json`)
Pine ke inputs ke naam se milte hain. Zaroori ones:

| Key | Matlab |
|---|---|
| `interval`, `period` | Chart timeframe aur kitna data (15m ke liye max `60d`, 1h ke liye max `730d`, 1d ke liye `2y`) |
| `signal_bars` | Kitni pichli candles ke signal dikhane hain (2 rakho, kyunki GitHub cron late chalta hai) |
| `mature_bars` | Maturity window |
| `use_ema_filter`, `ema_len` | EMA trend filter |
| `use_htf_zone`, `htf_interval`, `htf_zone_mode` | HTF zone confluence (`Overlap` / `Inside`) |
| `remove_zone_on_htf_fail` | HTF zone na mile to touch par zone hata do |
| `risk_reward`, `sl_buffer_pct` | Target RR aur SL buffer % |

Saare keys ki default values `scanner.py` ke upar `DEFAULTS` me hain.

## Local test
```bash
pip install -r requirements.txt
python scanner.py --demo            # synthetic data, internet nahi chahiye
python scanner.py                   # live Yahoo Finance data
python scanner.py --interval 1d --period 2y
```

## Dhyan rakhne wali baatein
- Data Yahoo Finance (`yfinance`) se aata hai, kabhi-kabhi delayed ya missing ho sakta hai. Ye trading advice nahi hai.
- GitHub scheduled runs 5-15 min late ho sakte hain, aur 60 din repo me activity na ho to schedule band ho jata hai.
- Duplicate alerts se bachne ke liye koi state save nahi hoti, isliye `signal_bars` bada rakhoge to wahi signal dubara aa sakta hai.
- Results TradingView se thode alag ho sakte hain (data history, volume aur EMA warm-up ka farak). Pehle 2-3 stocks TradingView se match karke dekh lo.
- HTF EMA trend filter (Pine section 8 ka HTF wala) is scanner me nahi hai, sirf chart EMA aur HTF zone filter hain.
