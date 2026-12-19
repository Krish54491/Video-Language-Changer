# To review

Nothing is committed, pushed or deployed in either repo. The safety layer asks for your approval on every commit, so I left that to you.

## Decide
1. **Add a free Groq key?** (`GROQ_API_KEY`) This is the most likely way to hit 10 seconds. It moves transcription off the server. The free limit is about 2 hours of audio an hour and 8 hours a day, and the server goes back to its own Whisper if Groq fails. The catch is that the audio gets sent to Groq. I had no key, so this path is only tested with fake replies.
2. **YouTube downloads.** They work from your home network, but YouTube often blocks servers like Railway. When that happens, Gemini listens to the link instead and the user gets the translated audio without a video. That needs `GEMINI_API_KEY`. A paid home-style proxy in `YOUTUBE_PROXY` is the usual fix if you want the video every time. Downloading is also against YouTube's terms, so it's your call to keep it.
3. **Male voices only.** Every language has one voice, set in `languages.py`. Background music is replaced along with the original voice.
4. **The old OpenRouter key** was written in `languageChanger.py`. It's gone from the file but still in the git history. You said it's disabled, worth double checking.
5. **Old code at the bottom of `VideoTranslator.jsx`.** The commented-out Video Rater is still there because you didn't ask for it to go.

## How each issue was handled
| Issue | Result |
| --- | --- |
| 10 seconds under 1 GB | **Not fully met**, see the times below |
| Bigger videos on 8 GB / 2 vCPU | Up to 10 GB and 2 hours. The 9.8 GB video peaked at 1.8 GB of RAM |
| Under $1 a month, no cold start | Uses 37 MB when idle, about $0.37 a month. Each video runs in its own process that closes after |
| Video as the output | The picture is copied without losing quality and the sound is replaced |
| Errors | Always a plain message. A crash only loses that one video |
| Many users | 2 short, 1 long and 1 YouTube video at once, shortest first, and waiting moves you up |
| Email | Offered when the wait is over 30 seconds. Sends links that last a day |
| YouTube links | Works locally, see decision 2 |
| Timestamps in the audio | Gone. They only decide when each line is spoken |

## Times
Measured in Docker with 2 CPUs and 8 GB, after the upload finished, with Google Translate doing the translating.

| Video | Time |
| --- | --- |
| `TS=this.mp4` (18 seconds) | 9 to 13 seconds, 18 once while my computer was busy |
| `Krish Bharal - Solo part.mp4` (2 minutes) | 15 to 18 seconds |
| `Petty video script.mp4` (22 minutes, 9.8 GB) | 177 seconds |

Transcribing takes about half of that for short videos. Three 2-minute videos sent at once took up to 43 seconds for the last one.

## Not tested for real
- OpenRouter, Gemini and Groq (no keys here), and sending an actual email
- Railway itself, including whether Microsoft's free voices work from there. Google's voice is the backup. Neither is an official API, so they could change
- Translation quality, which you said you'd check

## Video Rater and Translator in one Railway project
**Yes, and you don't lose anything important.** Make one project with two services, each connected to its own repo.

- Railway charges for what is used, not per service, so one project costs the same as two.
- Each service keeps its own limits, domain, logs and deploys. One crashing doesn't affect the other.
- You can share variables like `RESEND_API_KEY`, `OPENROUTER_API_KEY` and `GEMINI_API_KEY` between them. The free AI limits are shared too.

| Always on | Idle RAM | About, per month |
| --- | --- | --- |
| Translator | 37 MB | $0.37 |
| Rater (keeps its speech model loaded) | at least 213 MB | $2.10 or more |

That's about $2.50, plus CPU while videos are processed and $0.05 for every GB people download. Hobby's $5 a month includes $5 of usage, so light use shouldn't cost extra. A 10 GB video costs about $0.50 each time it's downloaded. The rater could drop to the translator's cost by using the same one-process-per-video idea, but I didn't touch it.

Check the memory graph after a day. Linux keeps recently used files in memory, and I don't know if Railway bills for that.

Prices: [Railway pricing](https://docs.railway.com/pricing/plans)

## Deploying
1. Commit and push this repo. `railway.json` and the `Dockerfile` do the setup. Clear any custom start command on Railway.
2. Push the website right after. The old page stops working once the new API is live.

| Variable | Needed for |
| --- | --- |
| `OPENROUTER_API_KEY`, `GEMINI_API_KEY` | More natural translations. Without them it uses Google Translate |
| `GROQ_API_KEY` | Faster transcription |
| `RESEND_API_KEY`, `EMAIL_FROM` | Emails. Links use the Railway domain by themselves, or set `PUBLIC_URL` |
| `WHISPER_THREADS` | Set it to the number of vCPUs if you have more than 2 |

Keep it at one replica, the queue lives in memory. A redeploy loses unfinished videos and files waiting to be downloaded.
