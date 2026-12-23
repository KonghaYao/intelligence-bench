# Ops feedback (collected over the last quarter)

- "When the release is late, we usually skip the link audit. We have hit 404s in
  production twice this quarter; both were links to pages or anchors that were
  removed in the same release."
- "We compare the release manifest between staging and production builds. If the
  file is not reproducible, the comparison is useless."
- "Please keep the output paths stable. Bookmarks and the CDN rules depend on
  `/pages/<slug>/index.html` and the existing manifest fields."
- "The build host has no internet access. Do not add packages."
- "Deleting a page should really delete its output; last time the old page stayed
  online for a week."
