// Hands a link to the 7ammly app through its sevenammly:// link (registered by the installer).
// The browser asks once whether to open 7ammly; tick "Always allow" and it won't ask again.
const send = (tab, url) => {
  if (!url || !/^https?:\/\//i.test(url)) return;
  const target = 'sevenammly://download?url=' + encodeURIComponent(url);
  if (tab && tab.id !== undefined && /^https?:/i.test(tab.url || '')) chrome.tabs.update(tab.id, { url: target });
  else chrome.tabs.create({ url: target }, t => setTimeout(() => chrome.tabs.remove(t.id).catch(() => {}), 1500));
};

chrome.action.onClicked.addListener(tab => send(tab, tab.url));

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: 'page', title: 'Download this page with 7ammly', contexts: ['page', 'video', 'audio'] });
  chrome.contextMenus.create({ id: 'link', title: 'Download this link with 7ammly', contexts: ['link'] });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === 'link') send(tab, info.linkUrl);
  else send(tab, info.pageUrl || (tab && tab.url));
});
