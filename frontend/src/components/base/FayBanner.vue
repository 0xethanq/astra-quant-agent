<script setup lang="ts">
defineProps<{
  scene: 'orbit' | 'harbor' | 'forest' | 'city' | 'alpine';
}>();
</script>

<template>
  <div class="fay-banner" :class="scene">
    <div class="scenery" aria-hidden="true">
      <img v-if="scene === 'forest' || scene === 'harbor' || scene === 'alpine'"
        src="../../assets/fay-wave.svg" alt="" class="waving" />
      <img v-else src="../../assets/fay.svg" alt="" />
    </div>
    <div class="caption">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.fay-banner {
  position: relative;
  isolation: isolate;
  overflow: hidden;
  display: flex;
  align-items: center;
  width: 100%;
  min-height: 130px;
  border-radius: var(--r-card);
  background: radial-gradient(ellipse at 65% 125%, #83baff30, transparent 72%), var(--night);
  box-shadow: var(--ds-shadow-card);
  container-type: inline-size;
}
.orbit {
  --night: #161e48;
  --sky: url('../../assets/orbit.svg'), radial-gradient(ellipse at 72% 100%, #9971eb, #373b96 52%, #151938);
}
.harbor {
  --night: #232b52;
  --sky: url('../../assets/harbor.svg'), radial-gradient(ellipse at 69% 76%, #ffe3a2, #ff9c86 27%, #986ea3 57%, #454782);
}
.forest {
  --night: #0b2d40;
  --sky: url('../../assets/forest.svg'), linear-gradient(155deg, #101e40, #1b586c 52%, #66cdc2);
}
.city {
  --night: #112649;
  --sky: url('../../assets/city.svg'), linear-gradient(#142761, #5ca6ed 70%, #1d3c71);
}
.alpine {
  --night: #132647;
  --sky: url('../../assets/polar-sky.svg');
}
.scenery {
  position: absolute;
  inset: 0 0 0 auto;
  width: min(100%, 542px);
  z-index: -1;
  pointer-events: none;
  background-image: var(--sky);
  background-size: 542px 130px, 100% 100%;
  background-position: center bottom;
  background-repeat: no-repeat;
  mask-image: linear-gradient(90deg, transparent, black 42%);
}
.scenery img {
  position: absolute;
  right: 6%;
  bottom: 0;
  height: min(100%, 126px);
  width: auto;
}
.scenery .waving { right: 5%; bottom: 3%; height: min(96%, 124px); }
.caption {
  padding: var(--ds-space-4) var(--ds-space-5);
  max-width: 56%;
  overflow-wrap: anywhere;
}
.caption :slotted(h1), .caption :slotted(h2) {
  margin: 0;
  color: white;
  font: 600 var(--text-3xl) / var(--leading-tight) var(--font-display);
  letter-spacing: var(--track-title);
}
@container (max-width: 730px) {
  .scenery { mask-image: linear-gradient(90deg, transparent 34%, black 68%); }
  .caption { padding-inline: var(--ds-space-4); }
  .caption :slotted(h1), .caption :slotted(h2) { font-size: var(--text-2xl); }
}
@container (max-width: 480px) {
  .scenery {
    background-position: 57% bottom, center;
    mask-image: linear-gradient(90deg, transparent 36%, rgb(0 0 0 / 30%) 55%, black 70%);
  }
  .scenery img { width: min(34%, 112px); height: auto; right: 1%; }
  .scenery .waving { height: auto; right: 2%; }
  .caption { max-width: 60%; }
  .caption :slotted(h1), .caption :slotted(h2) { font-size: var(--text-xl); }
}
</style>
