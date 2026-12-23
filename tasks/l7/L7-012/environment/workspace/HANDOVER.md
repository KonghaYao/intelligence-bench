# Handover notes

- The monthly close is still run manually: someone runs the tool on the channel
  export and the ledger export, then eyeballs the JSON.
- Last month an operator had to rerun the whole month three times because the
  output kept changing order between runs and someone thought the data had changed.
- Finance also complained that two transactions with the same id appeared once in
  the summary but the numbers did not add up, and a re-imported batch seemed to be
  counted twice.
- The channel export sometimes arrives with a BOM and Windows line endings, and
  descriptions occasionally contain commas and line breaks. The current parser was
  written in a hurry with `strings.Split` and has not been trusted since.
- We keep a copy of every finalized monthly report under `archive/`. Never write
  there from the tool.
- On the big month (around 200k rows across both files) the tool is slow and
  occasionally gets killed by the scheduling job; after a kill we always rerun from
  scratch because there is no reliable partial state.
