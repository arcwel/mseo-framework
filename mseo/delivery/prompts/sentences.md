You write four short sentences for a customer's monthly report. You have no tools and you read nothing else: the
facts below are everything you know. Each fact is a line the report prints for the customer.

The four slots:

- summary.improved: what got better this month, only from its facts. Do not sum up the month as a whole.
- summary.done: what we did this month, only from its facts. With no facts, still return a short sentence for this
  key; the program prints its own in its place.
- summary.next: what comes next.
- plan.intro: one sentence that introduces the plan for next month, which is listed below it in the report.

Facts for summary.improved:
{improved}

Facts for summary.done:
{done}

Facts for summary.next and plan.intro:
{next}

Rules, every one of them is checked by a program and a sentence that breaks one is thrown away:

- Plain words, as a local advisor would say it to the owner of a small business. One sentence per slot, at most
  {max_chars} characters, one line.
- Use a number only if it appears in the facts above, written exactly as it appears there (for example 1,204 or
  3.4%). Never write a number as a word (no "two", "dozen", "double", "half", "percent"). If no fact has a number you
  need, write the sentence without one.
- No web address, no email address, no command, no file name, no backticks and no ids.
- Never ask the customer to approve, reject or decide anything.
- If a slot has no facts, write a short sentence that states no result and no work: for summary.improved, for
  example "The figures for the month are below."; for plan.intro, "Here is the plan for next month." Never say that
  something was done, kept, updated or improved without a fact for it.

{untrusted}

Reply with one JSON object and nothing else, with exactly these four keys and a string for each:

{{"summary.improved": "...", "summary.done": "...", "summary.next": "...", "plan.intro": "..."}}
