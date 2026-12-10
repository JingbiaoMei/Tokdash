/**
 * TokDash v4 Animation System - Micro-Interactions
 * Handles chip hover/click spring pulses, cache hit rate and share bars,
 * filter row transitions, and settings panel reveals.
 */

import { animate, createSpring } from '../anime.esm.js';
import { respectsReducedMotion } from './reduced-motion.js';
import { stopAnimation } from './anime-stop.js';

export function initChipInteractions(selector = '.modern-tool-pill, .quick-range-btn') {
  if (respectsReducedMotion()) return;

  const chips = document.querySelectorAll(selector);
  chips.forEach(chip => {
    if (chip.dataset.chipAnimBound === 'true') return;
    chip.dataset.chipAnimBound = 'true';

    chip.addEventListener('mouseenter', () => {
      animate(chip, {
        scale: 1.05,
        duration: 300,
        ease: 'outBack'
      });
    });

    chip.addEventListener('mouseleave', () => {
      animate(chip, {
        scale: 1.0,
        duration: 200,
        ease: 'outExpo'
      });
    });

    chip.addEventListener('click', () => {
      try {
        const springEase = createSpring({ bounce: 0.4, duration: 500 });
        animate(chip, {
          scale: [0.92, 1],
          ease: springEase,
          duration: 500
        });
      } catch (e) {
        animate(chip, {
          scale: [0.92, 1],
          duration: 300,
          ease: 'outBack'
        });
      }
    });
  });
}

// In-flight animations per cache bar. anime keeps ticking on an element even
// after other code writes style.width directly, so the width animation of the
// previous period happily overwrote the empty-period reset to 0% on its next
// tick — a stale-width bar under an em-dash label. Track the handles so the
// next render, or a reset, can stop them first.
function stopCacheBarAnims(barEl) {
  const anims = barEl.__cacheBarAnims || [];
  barEl.__cacheBarAnims = [];
  anims.forEach(stopAnimation);
}

// Stops whatever animateCacheHitBar or animateShareBar left running on the bar.
export function stopCacheHitBar(barEl) {
  if (barEl) stopCacheBarAnims(barEl);
}

function clampPercentage(percentage) {
  return Math.max(0, Math.min(100, Number(percentage) || 0));
}

// A hit-rate bar: its colour grades the rate itself (red, amber, green), so it
// is animated along with the width. Not for a segment of a share-of-total bar,
// whose colour names a category: see animateShareBar.
export function animateCacheHitBar(barEl, percentage) {
  if (!barEl) return;
  const pct = clampPercentage(percentage);

  let targetColor = '#ef4444'; // Red < 50%
  if (pct >= 80) {
    targetColor = '#22c55e'; // Green > 80%
  } else if (pct >= 50) {
    targetColor = '#f59e0b'; // Amber 50-80%
  }

  stopCacheBarAnims(barEl);

  if (respectsReducedMotion()) {
    barEl.style.width = `${pct}%`;
    barEl.style.backgroundColor = targetColor;
    return;
  }

  // Animate width from 0% to actual% over 1000ms
  barEl.style.width = '0%';
  barEl.__cacheBarAnims = [
    animate(barEl, {
      width: `${pct}%`,
      duration: 1000,
      ease: 'outExpo'
    }),
    // Color transition over 600ms
    animate(barEl, {
      backgroundColor: targetColor,
      duration: 600,
      ease: 'inOutSine'
    })
  ];
}

// A segment of a share-of-total bar, such as the cache-read segment of the
// Token Composition bar. Its colour is its CSS class, the one its legend dot
// uses too, so only the width moves. Run through animateCacheHitBar, a 69.9%
// cache share was graded like a hit rate and painted amber inline, the colour
// of the Generation Output segment beside it.
export function animateShareBar(barEl, percentage) {
  if (!barEl) return;
  const pct = clampPercentage(percentage);

  // Stop first: a colour tween still in flight would write its colour back
  // over the reset below on its next tick.
  stopCacheBarAnims(barEl);
  // Hand the colour back to the class, whatever painted it inline before: the
  // hit-rate animation of an earlier page version, or an earlier paint.
  barEl.style.backgroundColor = '';

  if (respectsReducedMotion()) {
    barEl.style.width = `${pct}%`;
    return;
  }

  barEl.style.width = '0%';
  barEl.__cacheBarAnims = [
    animate(barEl, {
      width: `${pct}%`,
      duration: 1000,
      ease: 'outExpo'
    })
  ];
}

export function animateFilterRowAdd(rowEl) {
  if (!rowEl) return;
  if (respectsReducedMotion()) {
    rowEl.style.opacity = '1';
    rowEl.style.height = '';
    return;
  }

  rowEl.style.opacity = '0';
  rowEl.style.overflow = 'hidden';

  const fullHeight = rowEl.scrollHeight || 40;
  rowEl.style.height = '0px';

  animate(rowEl, {
    height: [`0px`, `${fullHeight}px`],
    opacity: [0, 1],
    duration: 300,
    ease: 'outExpo',
    onComplete: () => {
      rowEl.style.height = '';
      rowEl.style.overflow = '';
    }
  });
}

export function animateFilterRowRemove(rowEl, onComplete) {
  if (!rowEl) {
    if (typeof onComplete === 'function') onComplete();
    return;
  }

  if (respectsReducedMotion()) {
    if (rowEl.parentElement) rowEl.remove();
    if (typeof onComplete === 'function') onComplete();
    return;
  }

  const fullHeight = rowEl.offsetHeight || 40;
  rowEl.style.overflow = 'hidden';

  animate(rowEl, {
    height: [`${fullHeight}px`, '0px'],
    opacity: [1, 0],
    duration: 200,
    ease: 'inOutSine',
    onComplete: () => {
      if (rowEl.parentElement) rowEl.remove();
      if (typeof onComplete === 'function') onComplete();
    }
  });
}

export function animateSettingsToggle(panelEl, isOpen, onComplete) {
  if (!panelEl) {
    if (typeof onComplete === 'function') onComplete();
    return;
  }

  if (respectsReducedMotion()) {
    panelEl.style.opacity = isOpen ? '1' : '0';
    panelEl.style.transform = 'none';
    panelEl.style.display = isOpen ? 'block' : 'none';
    if (typeof onComplete === 'function') onComplete();
    return;
  }

  if (isOpen) {
    panelEl.style.display = 'block';
    panelEl.style.opacity = '0';
    panelEl.style.transform = 'translateY(-8px)';

    animate(panelEl, {
      translateY: [-8, 0],
      opacity: [0, 1],
      duration: 300,
      ease: 'outExpo',
      onComplete: () => {
        if (typeof onComplete === 'function') onComplete();
      }
    });
  } else {
    animate(panelEl, {
      translateY: [0, -8],
      opacity: [1, 0],
      duration: 200,
      ease: 'inOutSine',
      onComplete: () => {
        panelEl.style.display = 'none';
        panelEl.style.opacity = '';
        panelEl.style.transform = '';
        if (typeof onComplete === 'function') onComplete();
      }
    });
  }
}

export default {
  initChipInteractions,
  animateCacheHitBar,
  animateShareBar,
  stopCacheHitBar,
  animateFilterRowAdd,
  animateFilterRowRemove,
  animateSettingsToggle
};
