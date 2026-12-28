# Triage an incident report

Someone saw something: an IOC, a WAF or SIEM alert, a burst of errors, a mail from a researcher.
The job is to say what happened, what did not, and what is still open, early enough to matter
and without a claim that later has to be taken back.

## First, in this order

1. **Write down what was reported**, word for word: source, time with time zone, host, path,
   address, count. Mark who observed it and who only passed it on.
2. **Is it still going on, and does it work?** Look for success, not only for errors: a probe
   that parses answers 200. Compare the same source, session and time window across all
   statuses.
3. **Is anything urgent for a human?** A working exploit, a leaked credential, data that left.
   Say it at once with what is proven so far, then go on. The full report can wait, this cannot.

## Find the cause

- Take the exact version that is deployed and reproduce it **locally**. A stack trace from the
  report plus the same error from your own request is proof. A resemblance is not.
- Separate three questions that get mixed up: what caused the error, whether it is a weakness,
  and who sent it. An answer to one is no answer to the others.
- Ask what the sender had to know. A value that only appears in your public client code means
  someone read your application. A path of another product means a scan of the whole internet.
- An address proves little: proxies, shared networks and your own monitoring or testers. Before
  calling traffic hostile, or not internal, ask whether a pentest or a scan was planned.
- Never name a tool or a group because it is in the news. Name it when the traffic shows it.

## Alarms you already have

Before anyone builds a decoy, look for events that no honest use of your application can
produce: a request for another customer's record, a body the framework cannot parse, a refused
signature, a token used twice. If they are logged, they are alarms without new code. Ask for a
detection rule on them.

A planted decoy (a credential or record nothing uses) is a useful next step, because any touch
is a signal. It does not hold off a capable attacker, and some automated tools recognise decoys.
Agree it with whoever watches the alerts, or it will be chased as a real incident. It must open
nothing, sit beside no real data, and be listed where the next developer finds it.

## Report

```
What was reported   <source, time, one sentence>
Status              ongoing / stopped / unknown, and since when
Proven              <statement> (evidence)
Likely              <statement> (what would settle it)
Unknown             <question> (who holds the data)
Impact              what they got, what they could have got, how we know
Now                 stopgap, owner, what it does not cover
Next                fix, test that pins it, detection rule
```

**Data to ask for**, when the logs are with another team: the exact window with time zone, every
request of the same source in all statuses, the client address as the edge saw it, session or
user id (masked), the matching application log lines by request id, restarts and CPU of the
service, and the rule and mode of the WAF.

**The message to the other team** is short, in their language, and carries the labels: what is
proven, what is assumed and by whom, one clear request. Write an assumption so that it survives
being forwarded: "we have not checked whether this address is ours", not "probably external".
Before you propose to block or deny something, list the honest traffic that looks the same, and
propose alert mode first when you cannot rule it out.

Afterwards, save what the next person cannot see in the code: the cause, what was ruled out and
how, and which log line would have told you sooner.
