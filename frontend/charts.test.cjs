// Run: node frontend/charts.test.cjs
const assert = require('node:assert/strict');

let now = Date.parse('2026-09-26T12:00:00Z');
Date.now = () => now;
const frames = [];
global.window = {
    innerWidth: 1200,
    matchMedia: () => ({ matches: false }),
    requestAnimationFrame: callback => frames.push(callback),
};
global.getComputedStyle = () => ({ fontFamily: 'sans-serif', getPropertyValue: () => '#888' });
const elements = new Map();
global.document = { getElementById: id => elements.get(id) };

const Chart = require('./vendor/chart.umd.min.js');
class AnimatedPlatform extends Chart.BasicPlatform {
    updateConfig() {}
}
global.Chart = class extends Chart {
    constructor(canvas, config) {
        config.platform = AnimatedPlatform;
        // The readout uses numeric timestamps; this avoids needing a date adapter.
        config.options.scales.x.type = 'linear';
        super(canvas, config);
    }
};

(async () => {
    const charts = await import('./js/charts.js');
    const { createChart, toggleCore, destroyAllCharts, setZone } = charts;
    // Plume times read in the place's zone; a bad name leaves the last one
    assert.equal(charts.zone, 'America/New_York');
    setZone('Pacific/Honolulu');
    setZone('Nowhere/Land');
    assert.equal(charts.zone, 'Pacific/Honolulu');
    for (const mode of ['spaghetti', 'bands', 'both']) {
        window.innerWidth = mode === 'bands' ? 390 : 1200;
        window.matchMedia = () => ({ matches: mode === 'bands' });
        const readout = { innerHTML: '', classList: { toggle() {} }, addEventListener(type, fn) { this[type] = fn; } };
        const canvas = { width: 600, height: 300, getContext: () => ctx };
        const ctx = new Proxy({ canvas, length: undefined, measureText: text => ({ width: String(text).length * 6 }) }, {
            get: (target, key) => key in target ? target[key] : () => {},
        });
        elements.set('chart-3hrly-TMP', canvas);
        elements.set('readout-3hrly-TMP', readout);
        const points = y => [-3600000, 3600000, 7200000].map(offset => ({ x: now + offset, y }));
        const chart = createChart('3hrly-TMP', {
            M01: points(44), M02: points(58), RRFS: points(57),
            Mean: points(50).map(p => ({ ...p, p10: 40, p25: 46, p75: 54, p90: 60 })),
        }, [], mode);
        assert.ok(readout.innerHTML, `${mode}: initial readout is populated`);
        assert.doesNotMatch(readout.innerHTML, /NaN|undefined/, `${mode}: initial readout is finite`);
        for (let i = 0; frames.length && i < 10; i++) {
            now += 100;
            frames.shift()();
        }
        assert.match(readout.innerHTML, /50°/, `${mode}: animation updates the mean without interaction`);
        // The learned range wherever it is drawn; the members' own span with only lines
        assert.match(readout.innerHTML, mode === 'spaghetti' ? /Members<\/span>\s*<span class="ro-value">44°–58°/ : /Range<\/span>\s*<span class="ro-value">40°–60°/, `${mode}: range matches the data`);
        const kinds = new Set(chart.data.datasets.map(d => d._core));
        assert.deepEqual([...kinds].sort(), mode === 'bands' ? ['Mean'] : ['MEM', 'Mean', 'RRFS'].sort(), `${mode}: the buttons' lines`);
        // On its way to the map link the hour stays; a press there does not take the focus off the chart
        let kept = false;
        const when = () => /ro-when">([^<]*)/.exec(readout.innerHTML)[1];
        canvas.onkeydown({ key: 'ArrowRight', preventDefault() {} });
        const hour = when();
        assert.match(hour, /^\+/, `${mode}: an arrow key steps the hour`);
        readout.onmousedown({ preventDefault() { kept = true; } });
        assert.ok(kept, `${mode}: a press on the readout`);
        canvas.onblur({ relatedTarget: { closest: () => readout } });
        const leaveLink = to => { document.activeElement = { closest: () => to }; readout.focusout(); return new Promise(r => setTimeout(r)); };
        await leaveLink(canvas);
        assert.equal(when(), hour, `${mode}: between the chart and its link`);
        await leaveLink(null);
        assert.equal(when(), 'Now', `${mode}: past the link`);
        canvas.onkeydown({ key: 'ArrowRight', preventDefault() {} });
        canvas.onblur({ relatedTarget: null });
        assert.equal(when(), 'Now', `${mode}: away from the chart`);
        canvas.ontouchend();
        assert.match(readout.innerHTML, /50°/, `${mode}: touch release restores the readout`);
        toggleCore('3hrly-TMP', 'Mean');
        chart.draw();
        assert.doesNotMatch(readout.innerHTML, /ro-label">Best estimate</, `${mode}: hidden mean leaves the readout`);
        destroyAllCharts();
        while (frames.length) frames.shift()();
    }
    console.log('Chart readout checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
