import unittest
from app.services.transport.tracking import object_identity_uid

class ObjectIdentityTests(unittest.TestCase):
    def test_same_track_same_analysis_is_stable(self):
        a=object_identity_uid("analysis-session-a",0,17)
        self.assertEqual(a,object_identity_uid("analysis-session-a",0,17))

    def test_video_and_epoch_are_namespaced(self):
        a=object_identity_uid("video-a",0,17)
        self.assertNotEqual(a,object_identity_uid("video-b",0,17))
        self.assertNotEqual(a,object_identity_uid("video-a",1,17))
        self.assertNotEqual(a,object_identity_uid("video-a",0,18))

if __name__=="__main__":unittest.main()
