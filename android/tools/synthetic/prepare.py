"""Generate a disposable Android tree. Never patch the release or ordinary .gate source set."""
from pathlib import Path
import shutil
import sys

here = Path(__file__).resolve().parent
android = here.parents[1]
out = Path(sys.argv[1]).resolve()
out.mkdir(mode=0o700, parents=True, exist_ok=False)
for name in ('build.gradle.kts', 'gradle.properties', 'settings.gradle.kts', 'gradlew',
             'app/build.gradle.kts', 'app/proguard-rules.pro',
             'app/build/nativeLibs/arm64-v8a/libdmsg_core.so'):
    (out / name).parent.mkdir(exist_ok=True, parents=True)
    shutil.copy2(android / name, out / name)
shutil.copytree(android / 'app/src/main', out / 'app/src/main')


def patch(path, before, after, *, expected=1):
    text = path.read_text()
    if text.count(before) != expected:
        raise ValueError(f'Unexpected integration point: {path} {before!r}')
    path.write_text(text.replace(before, after))


patch(out / 'app/build.gradle.kts', 'val clientRelease =',
      'check(providers.gradleProperty("gateInstall").orNull == "true")\nval clientRelease =')
main = out / 'app/src/main/java/org/dmsg/client'
shutil.copy2(here / 'SyntheticAudio.kt', main)
patch(main / 'CallSessionOwner.kt', 'routing, finished = { result ->',
      'routing, syntheticEpoch = mediaEpoch.toLong(), outputMuted = true, finished = { result ->')
audio = main / 'CallAudio.kt'
patch(audio, 'private val outputMuted: Boolean = false,', 'private val outputMuted: Boolean, syntheticEpoch: Long,')
patch(audio, 'private val submitted = AtomicLong(0)', '''private val submitted = AtomicLong(0)
    private val signal = SyntheticAudio(syntheticEpoch)
    init { require(app.packageName == "org.dmsg.client.gate" && outputMuted) }''')
patch(audio, 'val count = record.read(pcm, valid, pcm.size - valid, AudioRecord.READ_BLOCKING)',
      '''val count = record.read(pcm, valid, pcm.size - valid, AudioRecord.READ_BLOCKING)
                if (count > 0) signal.replace(pcm, valid, count, readPosition)''')
patch(audio, 'if (localMuted.get() || !platform.probeMode && micMuted) pcm.fill(0)',
      'if (localMuted.get() || !platform.probeMode && micMuted) { pcm.fill(0); signal.mutedBatches++ }', expected=2)
patch(audio, 'silence = startup.silence(depth, valid)', '''signal.inspect(pcm, valid)
                        silence = startup.silence(depth, valid)''')
patch(audio, 'finished(snapshot())', 'try { signal.save(app.cacheDir) } finally { finished(snapshot()) }')
test = out / 'app/src/androidTest/java/org/dmsg/client/CallClientGatesTest.kt'
test.parent.mkdir(parents=True)
body = (android / test.relative_to(out)).read_text().rstrip()
if not body.endswith('}'):
    raise ValueError('Missing end of test class')
test.write_text(body[:-1] + (here / 'Methods.kt.inc').read_text() + '}\n')
