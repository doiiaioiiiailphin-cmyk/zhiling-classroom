export function formatEtaSeconds(etaSeconds?: number): string | null {
  if (typeof etaSeconds !== 'number' || !Number.isFinite(etaSeconds) || etaSeconds < 0) {
    return null;
  }
  const totalSeconds = Math.round(etaSeconds);
  if (totalSeconds === 0) {
    return '即将完成';
  }
  if (totalSeconds < 60) {
    return `预计剩余 ${totalSeconds} 秒`;
  }
  if (totalSeconds < 3600) {
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return seconds > 0 ? `预计剩余 ${minutes} 分 ${seconds} 秒` : `预计剩余 ${minutes} 分钟`;
  }
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  return minutes > 0 ? `预计剩余 ${hours} 小时 ${minutes} 分钟` : `预计剩余 ${hours} 小时`;
}
