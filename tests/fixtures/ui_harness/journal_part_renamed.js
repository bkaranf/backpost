// Planted in a copy of the built app page (tests/test_ui_walk_inventory_slow.py): the Journal page loses the id that
// the walk's Journal group names as its part (GROUP_PART in tools/ui_walk.mjs), as a later rename of the page would.
// The page's rules allow only script files of the page's own folder, so the plant is a file.
new MutationObserver(() => {
  const page = document.getElementById('page-journal');
  if (page) page.id = 'page-journal-renamed';
}).observe(document.documentElement, { childList: true, subtree: true });
