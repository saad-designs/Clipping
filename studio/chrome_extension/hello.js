// Tells the Loose Cut dashboard that the add-on is installed in this Chrome.
document.documentElement.dataset.submitter = chrome.runtime.getManifest().version;
