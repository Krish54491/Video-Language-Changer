# Issues to be fixed

- Current way of transcribing takes too long, time for response needs to be cut down to an amount a user would wait, 10 seconds at most for a video less than 1 GB
- should be able to support larger videos when on a railway cloud with 8 GB of RAM and 2 vCPU.
- Currently costs too much to have on continuously, so needs to be serverless; we don't want it to be serverless because of cold starting, make it so it doesn't cost more than a dollar per month
- Have an output form that is the video with the replaced
- Fallbacks, on errors system should not crash, but tell the user what went wrong
- Multiple users handling, we have a system that handles this currently, but it's bare bones instead make sure the system
  - handles multiple user requests at once if it can
  - maintains a priority queue(based on sizes)
  - supports being sent the files via email later if the video is above a certain threshold(whatever will take more than 30 seconds to process)
- Youtube video link input, there should be another way to translate which is via youtube link. The AI will then translate the youtube video(these are more costly because it requires downloading the video(to my knowledge))
- Make sure timestamps aren't outputed as audio track

# Testing

To test the system I have provided a few videos in ./test videos
<br>
Use all of these videos as an indictor of performance based on their size and length
<br>
The quality of the translation I will test more indepth myself for the video and audio
