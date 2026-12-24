# Asking a person

The person who answers may be on a phone, knows the product as a user, and has read neither your brief nor your code. A
question that cannot be decided from its own text is not ready to send.

Every question holds, in this order:

1. **The question in one plain sentence.**
2. **What it is about**, in two to five sentences: the feature in a user's words, what works already, why this came up now.
3. **Every name and number spelled out.** Not "criterion A3 fails with #41", but "the export must keep the column order
   (criterion A3); the change that landed yesterday sorts the columns by name (#41)".
4. **The options**, two to four of them. For each: what happens then, and what it costs or risks.
5. **What you recommend**, and the one reason that decides it.

```
lane ask "Should deleted invoices stay in the export?

The export writes all invoices of a year into one file for the tax office. Until now it left deleted ones out. The new
rule 'numbers must have no gaps' (criterion A3 of this task) cannot be met that way." \
  --option "Keep them, marked as deleted. No gaps. People see 'deleted' rows in the file." \
  --option "Leave them out, and list the missing numbers on a last page. The file stays clean; half a day more work." \
  --recommend "The first: it meets the rule without new screens, and it can be changed later." \
  --blocks "Only the export button. The rest of the lane goes on."
```
