// Tailwind's compiler retains every previously discovered class. Until a
// stylesheet changes, only inserted subtrees and class edits can supply new ones.
const changedClasses = new Set();
const addedRoots = new Set();

function recordClassChanges(record) {
    if (record.type === 'attributes') changedClasses.add(record.target);
    for (const node of record.addedNodes) {
        if (node.nodeType === 1) addedRoots.add(node);
    }
}

function classElements(full) {
    if (full) {
        changedClasses.clear();
        addedRoots.clear();
        return document.querySelectorAll('[class]');
    }
    const elements = new Set();
    for (const node of changedClasses) {
        if (document.contains(node)) elements.add(node);
    }
    for (const node of addedRoots) {
        if (!document.contains(node)) continue;
        elements.add(node);
        let ancestor = node.parentElement;
        while (ancestor && !addedRoots.has(ancestor)) ancestor = ancestor.parentElement;
        if (!ancestor) {
            for (const child of node.querySelectorAll('[class]')) elements.add(child);
        }
    }
    changedClasses.clear();
    addedRoots.clear();
    return elements;
}

function publishUtilities(css) {
    if (Ht.textContent !== css) Ht.textContent = css;
}
