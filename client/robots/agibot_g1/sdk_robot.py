"""GDK 1.5 BodyPose unit compatibility for the G1 deployment."""
import math

from a2d_sdk.robot import RobotDds
from genie_msgs_pb.srv.BodyPose_pb2 import BodyPose_Request


class Robot(RobotDds):
    def move_head(self, positions, uint_radian=False):
        # The SDK cache mixes head degrees, waist radians and lift metres.
        # BodyPose expects degrees and centimetres for ALL entries, including
        # the waist entries attached to a head-only request (joint_flag=3).
        values = list(self._body_pose_joint_states)
        values[0] = math.degrees(positions[0])
        values[1] = math.degrees(positions[1])
        values[2] = math.degrees(values[2])
        values[3] *= 100.0
        request = BodyPose_Request()
        request.joint_states.extend(values)
        request.joint_flag = 3
        return self._body_pose_client.send_request(request)

    # Tap existing subscriptions only. No extra publishers or SDK reads.
    diagnostics = None

    def arm_joint_state_callback(self, msg):
        try:
            return super().arm_joint_state_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('arm_joint_state', msg)

    def whole_body_status_callback(self, msg):
        try:
            return super().whole_body_status_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('whole_body_status', msg)

    def waist_joint_state_callback(self, msg):
        try:
            return super().waist_joint_state_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('waist_state', msg)

    def head_joint_state_callback(self, msg):
        try:
            return super().head_joint_state_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('neck_state', msg)

    def left_arm_force_callback(self, msg):
        try:
            return super().left_arm_force_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('left_arm_data', msg)

    def left_ee_data_callback(self, msg):
        try:
            return super().left_ee_data_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('left_ee_data', msg)

    def right_arm_force_callback(self, msg):
        try:
            return super().right_arm_force_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('right_arm_data', msg)

    def right_ee_data_callback(self, msg):
        try:
            return super().right_ee_data_callback(msg)
        finally:
            trace = self.diagnostics
            if trace is not None:
                trace.message('right_ee_data', msg)
