// Planted in a copy of the built app page (tests/test_ui_walk_inventory_slow.py): one button inside the Journal
// page, where a new control of that page would sit. The page's rules allow only script files of the page's own
// folder, so the plant is a file. It adds the button again when the page draws the section anew.
new MutationObserver(() => {
  const page = document.getElementById('page-journal');
  if (!page || document.getElementById('walk-planted-journal')) return;
  const button = document.createElement('button');
  button.type = 'button';
  button.id = 'walk-planted-journal';
  button.textContent = 'Planted';
  page.append(button);
}).observe(document.documentElement, { childList: true, subtree: true });
